import os,time,json,re,threading,subprocess
from pathlib import Path
import tkinter as tk
from tkinter import ttk
import monitor_v02 as old
from monitor_media import validate,save_copy,cpu_flags
import hidden_process
hidden_process.install(globals())
# HIDDEN_CHILD_MODULES_20261127
import monitor_media
hidden_process.install(vars(monitor_media))
hidden_process.install(vars(old))


class Model(old.MonitorModel):
 def _media_check(self,jid,status,data):
  p=self.workspace/'jobs'/jid/(jid+'.mp4')
  spec,_=old.read_json_retry(self.drive_root/'jobs_threejs'/jid/'job.json',attempts=1,pause=0)
  spec=spec or {}
  try:key=(jid,p.stat().st_size,p.stat().st_mtime_ns,json.dumps(spec,sort_keys=True))
  except OSError:key=(jid,None)
  if getattr(self,'_media_key',None)!=key:
   self._media_key=key;self._media_result=None;self._media_error=None
   def work():
    try:
     if not spec:raise ValueError('Expected job specification unavailable')
     expected=dict(status,**{k:spec[k] for k in ('fps','resolution_x','resolution_y','frame_start','frame_end') if k in spec})
     expected['frames_total']=len(spec['frames']) if spec.get('frames') else len(range(int(spec['frame_start']),int(spec['frame_end'])+1,int(spec.get('frame_step',1))))
     cfg,_=old.read_json_retry(Path(self.config['active_worker_config']));ff=cfg['ffmpeg_executable']
     result=validate(p,expected,ff,str(Path(ff).with_name('ffprobe.exe')))
     if self._media_key==key:self._media_result=result
    except Exception as exc:
     if self._media_key==key:self._media_error=str(exc)
   threading.Thread(target=work,daemon=True).start()
  data['media_validated']=bool(getattr(self,'_media_result',None))
  data['media_error']=getattr(self,'_media_error',None)

 def _metadata(self,jid):
  paths=[self.workspace/'jobs'/jid/'bundle'/'job.json',self.drive_root/'jobs_threejs'/jid/'job.json',self.drive_root/'jobs'/jid/'job.json']
  for path in paths:
   item,_=old.read_json_retry(path,attempts=1,pause=0)
   if item:
    title=item.get('human_title') or item.get('video_title') or item.get('title')
    if title:return f'{jid} | {title}'
  result=super()._metadata(jid)
  if 'Title unavailable' not in result:return result
  try:titles=json.loads((Path(__file__).parent/'job_titles.json').read_text(encoding='utf-8'))
  except (OSError,ValueError):titles={}
  serial=jid.split('_')[0]
  return f'{jid} | {titles.get(serial,serial+" render")}'
 def _render_started(self,jid,status):
  for key in ('render_started_at','render_started_utc','started_at_utc','started_at','start_time_utc'):
   value=status.get(key)
   if self._age(value) is not None:return 'Render started: '+self._ist(value)
  try:
   log=self.workspace/'logs'/(jid+'.log')
   with log.open('rb') as stream:text=stream.read(262144).decode('utf-8',errors='replace')
   for value in re.findall(r'\[([^\]]+)\] Attempt \d+; source bundle ',text):
    if self._age(value) is not None:return 'Render started: '+self._ist(value)+' (first logged attempt)'
  except OSError:pass
  try:
   start=int(status.get('frame_start',0));frame=self.workspace/'jobs'/jid/'frames'/f'{jid}_{start:04d}.png'
   if old.safe_png_header(frame):
    from datetime import datetime,timezone
    return 'First frame completed: '+self._ist(datetime.fromtimestamp(frame.stat().st_mtime,timezone.utc).isoformat())+' (start time not recorded)'
  except (OSError,TypeError,ValueError):pass
  return 'Render start: not recorded'
 def _liveness(self,data,hb,status,jid):
  state=status.get('state','idle')
  if state in ('failed','completed','idle'):return
  stamps=[]
  for value in [status.get('last_update_utc'),hb.get('last_update_utc') if hb.get('job_id')==jid and hb.get('state')!='idle' else None]:
   age=self._age(value)
   if age is not None:stamps.append((age,value))
  frame=data.get('frame_path')
  if frame:
   try:
    from datetime import datetime,timezone
    value=datetime.fromtimestamp(Path(frame).stat().st_mtime,timezone.utc).isoformat();stamps.append((self._age(value),value))
   except OSError:pass
  age,stamp=min(stamps,key=lambda x:x[0]) if stamps else (None,None)
  data['age']=self._age_text(age);data['last_update']=self._ist(stamp)
  if age is None or age>90:data['state_label']='Stale/offline - liveness unconfirmed'
  elif state=='rendering':
   frame_age=None
   if frame:
    try:frame_age=max(0,self.clock()-Path(frame).stat().st_mtime)
    except OSError:pass
   data['state_label']='Rendering' if frame_age is not None and frame_age<=90 else 'Worker online - waiting for next frame'
  else:data['state_label']='Encoding MP4' if state=='encoding' or 'assembling' in status.get('current_stage','') else state.replace('_',' ').capitalize()
  if state=='rendering' and data.get('render_count',0):data['stage']=f'Rendering: {data["render_count"]:,}/{data["render_total"]:,} frames complete'
 def refresh(self):
  if self.config.get('engine')=='blender':return super().refresh()
  hb,_=old.read_json_retry(self.workspace/'status'/'heartbeat_threejs.json');hb=hb or {}
  jid=hb.get('job_id')
  if not jid:
   paths=[p for p in (self.workspace/'status').glob('RS*.json') if '.' not in p.stem]
   paths.sort(key=lambda p:p.stat().st_mtime,reverse=True)
   jid=paths[0].stem if paths else ''
  current=self._status_for(jid) if jid else None
  if current:
   spec,_=old.read_json_retry(self.drive_root/'jobs_threejs'/jid/'job.json');spec=spec or {}
   current=dict(spec,**current);current['frame_start']=int(spec.get('frame_start',0));current['fps']=int(spec.get('fps',24))
   if current.get('state')=='rendering' and self.last_valid_status and self.last_valid_status.get('job_id')==jid:current['frames_completed']=max(current.get('frames_completed',0),self.last_valid_status.get('frames_completed',0))
   self.last_valid_status=current
  # Reuse v02 model with an in-memory heartbeat, leaving all source files untouched.
  original=old.read_json_retry
  def reader(path,*a,**kw):
   if Path(path)==self.workspace/'status'/'heartbeat.json':return dict(hb,job_id=jid),None
   if jid and Path(path)==self.workspace/'status'/(jid+'.json') and current:return current,None
   return original(path,*a,**kw)
  old.read_json_retry=reader
  try:data=super().refresh()
  finally:old.read_json_retry=original
  if hb.get('last_update_utc'):
   data['last_update']=self._ist(hb['last_update_utc']);data['age']=self._age_text(self._age(hb['last_update_utc']))
  status=self.last_valid_status or {};stage=status.get('current_stage','');state=status.get('state','idle')
  if 'assembling' in stage and 'Stale' not in data['state_label']: data['state_label']='Encoding MP4'
  if state=='completed':data['state_label']='Pending verification'
  receipt,_=old.read_json_retry(self.workspace/'status'/(jid+'.cloud_verified.json'),attempts=1,pause=0)
  receipt=receipt or {}
  if not receipt.get('cloud_download_verified'):
   receipt,_=old.read_json_retry(self.drive_root/'results'/(jid+'.cloud_verified.json'),attempts=1,pause=0);receipt=receipt or {}
  media=self.workspace/'jobs'/jid/(jid+'.mp4')
  try:size=media.stat().st_size
  except OSError:size=-1
  verified=bool(receipt.get('cloud_download_verified') is True and receipt.get('remote_file_id') and receipt.get('job_id')==jid and receipt.get('sha256')==status.get('output_sha256') and receipt.get('bytes')==size)
  if state=='completed':data['remote']='Remote Drive file ID, downloaded SHA256 and byte count verified' if verified else 'Copied to mounted Drive; remote sync not yet verified'
  data['cloud_verified']=verified
  if state=='completed':data['state_label']='Verified' if verified else 'Pending verification'
  data['approval']='Video approval: pending'
  data['device']='Chrome WebGL / ANGLE, last QA: AMD Radeon 740M (not a fresh GPU probe)'
  data['header']=self._metadata(jid)
  data['source']='Local status / Drive fallback (v02 safety checks)'
  done=2 if state=='completed' else 1 if state in ('uploading','syncing_to_drive','verifying') else 0
  data.update(export_count=done,export_total=2,export_percent=done*50,export_state='Complete' if verified else 'Working' if done or state=='encoding' or 'assembling' in stage else 'Not started',delivery_steps=done)
  data['media_validated']=False
  if state=='completed':
   self._media_check(jid,status,data)
   if not data['media_validated']:
    data['state_label']='Copied; remote Drive not verified' if not data.get('media_error') else 'MP4 validation failed'
    data['export_state']='Validation pending'
   elif not verified:data['state_label']='Media valid; cloud verification pending'
  data['render_started']=self._render_started(jid,status)
  self._liveness(data,hb,status,jid)
  return data
 def _latest_frame(self,jid,status):
  if self.config.get('engine')=='blender':return super()._latest_frame(jid,status)
  self._latest_frame_number=None
  if not re.fullmatch(r'[A-Za-z0-9_-]{1,180}',jid):return
  frames=old.resolve_under(self.workspace/'jobs'/jid/'frames',self.workspace/'jobs')
  if frames is None:return
  start=int(status.get('frame_start',0));expected=start+int(status.get('frames_completed',0))-1
  for number in range(expected,max(start-1,expected-12),-1):
   p=frames/f'{jid}_{number:04d}.png'
   try:
    if old.safe_png_header(p):self._latest_frame_number=number;return str(p)
   except OSError:pass
 def _existing_mp4(self,jid):
  if self.config.get('engine')=='blender':return super()._existing_mp4(jid)
  if not re.fullmatch(r'[A-Za-z0-9_-]{1,180}',jid):return
  p=self.workspace/'jobs'/jid/(jid+'.mp4')
  status=self.last_valid_status or {}
  return str(p) if p.is_file() and status.get('state')=='completed' else None

class Window(old.MonitorWindow):
 def _build(self):
  super()._build();ttk.Style(self.root).configure('Pending.Horizontal.TProgressbar',background='#dba747',lightcolor='#dba747',darkcolor='#dba747',bordercolor='#27313b');ttk.Style(self.root).configure('Validated.Horizontal.TProgressbar',background='#39c77a');self.model=Model(self.config);self.root.title('RenderDesk Monitor v03');self.root.geometry('1080x820')
  self.mode_label.configure(text='Blender rendering' if self.config.get('engine')=='blender' else 'Three.js rendering')
  # Keep identity outside the scrolling content so it cannot scroll away.
  self.identity_frame=tk.Frame(self.root,bg='#10171f')
  self.identity_frame.pack(side='top',fill='x',before=self.root.winfo_children()[0])
  self.pinned_header=tk.Label(self.identity_frame,text='RenderDesk',fg='#f4f7fa',bg='#10171f',font=('Segoe UI',17,'bold'),anchor='w',justify='left',wraplength=1000,padx=18,pady=10)
  self.pinned_header.pack(fill='x')
  self.started_label=tk.Label(self.identity_frame,text='Render start: checking',fg='#b8c6d0',bg='#10171f',font=('Segoe UI',10),anchor='w',padx=18,pady=3)
  self.started_label.pack(fill='x')
  self.header.pack_forget();self.job_id_label.pack_forget()
  self.tabs.select(self.latest_tab)
  tk.Button(self.latest_tab,text='Open latest frame',command=self.open_frame).pack(anchor='w',pady=4,before=self.frame_preview.master)
  self.logs=tk.Frame(self.tabs,bg='#10171f');self.tabs.add(self.logs,text='Logs / stages')
  self.logtext=tk.Text(self.logs,bg='#0a0e12',fg='#d8e0e8',height=14,font=('Consolas',9));self.logtext.pack(fill='both',expand=True)
  self.save_preview_button.configure(text='Save partial MP4');self.save_final_button.configure(text='Save final MP4')
  self._progress_animators['render'].animation_seconds=1.0
  self.step_label=tk.Label(self.latest_tab,bg='#10171f',fg='#d8e0e8',justify='left',anchor='w');self.step_label.pack(fill='x',before=self.frame_preview.master)
  self._done_at=None;self.root.after(1000,self._live_tick)
 def refresh(self):
  super().refresh()
  if self._closing:return
  identity=(self._latest_data or {}).get('header')
  if identity and (self._latest_data or {}).get('job_id'):self.pinned_header.configure(text=identity)
  self.started_label.configure(text=(self._latest_data or {}).get('render_started','Render start: not recorded'))
  self._progress_ui['export']['title'].configure(text='MP4 build / Drive sync')
  d=self._latest_data or {};s=self._latest_status or {};jid=s.get('job_id','');stage=s.get('current_stage','')
  self._progress_ui['export']['speed'].configure(text=stage)
  self.mode_label.configure(text='Blender rendering' if self.config.get('engine')=='blender' else 'Three.js rendering')
  if d.get('mp4_path'):
   self.play_button.configure(state='normal',text='Open final video')
  else:self.play_button.configure(text='View video so far')
  try:
   p=Path(self.config['local_workspace'])/'logs'/(jid+'.log')
   with p.open('rb') as f:f.seek(max(0,p.stat().st_size-16000));text=f.read().decode('utf-8',errors='replace')
   self.logtext.configure(state='normal');self.logtext.delete('1.0','end');self.logtext.insert('end',text);self.logtext.see('end');self.logtext.configure(state='disabled')
  except OSError:pass
  if s.get('state')=='completed' and d.get('cloud_verified') and d.get('media_validated') and self._encode_process is None and not getattr(self,'_download_busy',False):
   if self._done_at is None:self._done_at=time.time()
   if time.time()-self._done_at>8:self.close()
 def _live_tick(self):
  if self._closing:return
  status=self._latest_status or {};jid=status.get('job_id','');root=Path(self.config['local_workspace']);total=int(status.get('frames_total',0));count=int(status.get('frames_completed',0));start=int(status.get('frame_start',0))
  if re.fullmatch(r'[A-Za-z0-9_-]{1,180}',jid):
   frames=old.resolve_under(root/'jobs'/jid/'frames',root/'jobs')
   if frames and status.get('state') not in ('completed','failed'):
    # Only finalized PNGs count. Probe forward from the last confirmed frame.
    while count<total:
     p=frames/f'{jid}_{start+count:04d}.png'
     try:
      if not old.safe_png_header(p):break
     except OSError:break
     count+=1
    self._latest_status['frames_completed']=count
    if self.model.last_valid_status:self.model.last_valid_status['frames_completed']=count
    self._progress_animators['render'].observe(count,total,time.monotonic())
    if self._latest_data:self._latest_data.update(render_count=count,render_percent=100*count/total if total else 0)
   stage=str(status.get('current_stage',''));delivery=self._progress_ui['export']
   if 'assembling' in stage or status.get('state')=='encoding':
    try:
     p=root/'logs'/(jid+'.log')
     with p.open('rb') as f:f.seek(max(0,p.stat().st_size-12000));text=f.read().decode(errors='replace')
     matches=re.findall(r'frame=\s*(\d+)',text)
     if matches:
      done=min(total,int(matches[-1]));self._delivery_note=f'Encoding: {done:,}/{total:,} frames ({100*done/total:.1f}%)' if total else 'Encoding MP4'
     else:self._delivery_note='Encoding MP4, waiting for FFmpeg progress'
    except OSError:self._delivery_note='Encoding MP4, waiting for FFmpeg progress'
   elif status.get('state') in ('uploading','syncing_to_drive'):
    local=root/'jobs'/jid/(jid+'.mp4');remote=Path(self.config['drive_root'])/'results'/(jid+'.mp4.partial')
    try:
     done=remote.stat().st_size;size=local.stat().st_size;self._delivery_note=f'Upload: {done/1048576:.1f}/{size/1048576:.1f} MB copied, cloud verification pending'
    except OSError:self._delivery_note='Uploading, byte count not available'
   else:self._delivery_note=stage
  self.root.after(1000,self._live_tick)
 def _animate_progress(self):
  super()._animate_progress()
  if self._closing:return
  rate=self._progress_animators['render'].speed_per_minute()
  if rate is not None:self._progress_ui['render']['speed'].configure(text=f'Observed: {rate/60:.2f} frames/sec | {rate:.1f} frames/min')
  d=self._latest_data or {};done=max(0,min(2,int(d.get('delivery_steps',0) or 0)));ui=self._progress_ui['export'];ui['count'].configure(text=f'{done} / 2 steps');ui['percent'].configure(text=f'{done*50:.0f}%');ui['bar'].configure(value=done*50)
  if hasattr(self,'step_label'):self.step_label.configure(text='   '.join(('DONE ' if done>n else 'NOW ' if done==n else 'WAIT ')+name for n,name in enumerate(('MP4 build','MP4 upload'))))
  if d.get('cloud_verified'):self._delivery_note='Remote Drive downloaded SHA256 and byte count verified' # 'Verified: Drive size + mounted-copy SHA; no cloud MD5' if not (self.model.last_valid_status or {}).get('cloud_download_verified') else 'Cloud download SHA256 verified'
  if d.get('state_label')=='Pending verification':self.state_label.configure(text='Pending verification',fg='#f0c76c')
  elif d.get('cloud_verified'):self.state_label.configure(text='Verified',fg='#65d29d')
  self._progress_ui['export']['speed'].configure(text=getattr(self,'_delivery_note',(self._latest_data or {}).get('stage','Waiting')))
  if done==2 and not (d.get('media_validated') and d.get('cloud_verified')):
   for key in ('render','export'):
    u=self._progress_ui[key];u['percent'].configure(text='Not verified',fg='#f0c76c');u['bar'].configure(style='Pending.Horizontal.TProgressbar')
   self.step_label.configure(text='COPIED / CHECKING, not accepted as valid completion')
   self.state_label.configure(text='MP4 validation failed' if d.get('media_error') else 'Media valid; cloud verification pending' if d.get('media_validated') else 'Copied; remote Drive not verified',fg='#f0c76c')
   self._progress_ui['export']['speed'].configure(text=('Validation failed: '+d['media_error']) if d.get('media_error') else 'Media valid; awaiting cloud verification' if d.get('media_validated') else 'Checking exact frame count, fps, resolution and full decode')
  else:
   for key in ('render','export'):
    self._progress_ui[key]['bar'].configure(style='Validated.Horizontal.TProgressbar');self._progress_ui[key]['percent'].configure(fg='#39c77a')

  if self._progress_animation_after_id is not None:self.root.after_cancel(self._progress_animation_after_id)
  self._progress_animation_after_id=self.root.after(200,self._animate_progress)
 def open_frame(self):
  p=(self._latest_data or {}).get('frame_path')
  if p and Path(p).is_file():os.startfile(p)
 def _validated_encode_inputs(self):
  if self.config.get('engine')=='blender':return super()._validated_encode_inputs()
  s=self._latest_status or {};start=int(s.get('frame_start',0));count=int(s.get('frames_completed',0));jid=s.get('job_id','');fps=int(s.get('fps',24))
  if not re.fullmatch(r'[A-Za-z0-9_-]{1,180}',jid) or count<1:raise ValueError('No valid frames')
  root=Path(self.config['local_workspace']);frames=root/'jobs'/jid/'frames';end=start+count-1
  if not (frames/f'{jid}_{start:04d}.png').is_file() or not (frames/f'{jid}_{end:04d}.png').is_file():raise ValueError('Frames unavailable')
  cfg,_=old.read_json_retry(Path(self.config['active_worker_config']));ff=Path(cfg['ffmpeg_executable']);cache=self.config_path.parent/'cache';cache.mkdir(exist_ok=True)
  snapshot=cache/(jid+'_snapshot_'+str(count));snapshot.mkdir(exist_ok=True)
  for number in range(start,end+1):
   source=frames/f'{jid}_{number:04d}.png';target=snapshot/source.name
   if not target.exists():os.link(source,target)
  return dict(job_id=jid,start=start,end=end,count=count,fps=fps,frames_dir=snapshot,ffmpeg=ff,output=self._preview_output_path(jid,count),cache=cache)
 def _encode_then_play(self,item,temp,command):
  try:super()._encode_then_play(item,temp,command)
  finally:
   if '_snapshot_' in item['frames_dir'].name:
    import shutil
    shutil.rmtree(item['frames_dir'],ignore_errors=True)
 def play_preview(self):
  p=(self._latest_data or {}).get('mp4_path')
  if p:os.startfile(p);return
  super().play_preview()
 def download_final(self,kind='final'):
  if getattr(self,'_download_busy',False):return
  s=dict(self._latest_status or {});p=(self._latest_data or {}).get('mp4_path')
  if not p:return
  self._download_busy=True;self.download_info.configure(text='Checking native MP4 full decode, count, size, fps and SHA256...')
  def work():
   try:
    cfg,_=old.read_json_retry(Path(self.config['active_worker_config']));probe=str(Path(cfg['ffmpeg_executable']).with_name('ffprobe.exe'))
    record=validate(p,s,cfg['ffmpeg_executable'],probe);out=save_copy(p,self._download_root(),s['job_id'],kind,record);note='Verified original MP4 saved: '+str(out)
   except Exception as e:note='Download failed safely: '+str(e)
   self._download_busy=False
   if not self._closing:self.root.after(0,lambda:self.download_info.configure(text=note))
  threading.Thread(target=work,daemon=True).start()

if __name__=='__main__':
 import sys,socket,ctypes
 lock=socket.socket()
 try:lock.bind(('127.0.0.1',48254));lock.listen(1)
 except OSError:
  # Existing Monitor owns the local singleton port. Never create a duplicate.
  raise SystemExit(0)
 Window(Path(sys.argv[1])).run()
