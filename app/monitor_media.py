"""CPU-only MP4 validation and non-destructive downloads for RenderBridge Monitor."""
import hashlib,json,os,re,shutil,subprocess,time
from pathlib import Path

SAFE=re.compile(r'[A-Za-z0-9_-]{1,180}')
def sha(path):
 h=hashlib.sha256()
 with Path(path).open('rb') as f:
  for b in iter(lambda:f.read(1024*1024),b''):h.update(b)
 return h.hexdigest()
def cpu_flags():
 return getattr(subprocess,'CREATE_NO_WINDOW',0)|getattr(subprocess,'BELOW_NORMAL_PRIORITY_CLASS',0)
def eta_text(animator,now,paused=False):
 if paused:return 'ETA: unavailable while paused/offline'
 if animator.total and animator.observed>=animator.total:return 'ETA: render complete; encoding/verification may remain'
 rate=animator.speed_per_minute()
 if not rate or len(animator.samples)<2:return 'ETA: measuring actual progress'
 elapsed=now-animator.samples[-1][0]
 if elapsed>max(90,180/rate):return 'ETA: stalled, waiting for fresh frames'
 seconds=max(0,(animator.total-animator.observed)*60/rate)
 minutes=max(1,round(seconds/60))
 duration=f'{minutes//60}h {minutes%60}m' if minutes>=60 else f'{minutes}m'
 return f'ETA: about {duration}, based on recent frames'
def validate(path,status,ffmpeg,ffprobe):
 p=Path(path)
 if not p.is_file() or p.suffix.lower()!='.mp4' or '.partial' in p.name or p.stat().st_size<1:raise ValueError('No finalized MP4 available')
 before=(p.stat().st_size,p.stat().st_mtime_ns)
 result=subprocess.run([str(ffprobe),'-v','error','-count_frames','-show_streams','-of','json',str(p)],capture_output=True,text=True,timeout=600,creationflags=cpu_flags(),check=True)
 streams=json.loads(result.stdout)['streams']
 if len(streams)!=1 or streams[0].get('codec_type')!='video':raise ValueError('Expected silent single-video MP4')
 v=streams[0];count=int(status.get('frames_total') or int(status['frame_end'])-int(status.get('frame_start',1))+1)
 if v.get('codec_name')!='h264' or int(v.get('nb_read_frames',0))!=count:raise ValueError('Codec or exact frame count mismatch')
 for field,key in [('width','resolution_x'),('height','resolution_y')]:
  if status.get(key) and int(v[field])!=int(status[key]):raise ValueError('Native resolution mismatch')
 fps=float(status['fps']);num,den=map(int,v['avg_frame_rate'].split('/'))
 if abs(num/den-fps)>1e-7:raise ValueError('Frame rate mismatch')
 subprocess.run([str(ffmpeg),'-v','error','-xerror','-hwaccel','none','-threads','2','-i',str(p),'-f','null','-'],capture_output=True,timeout=1800,creationflags=cpu_flags(),check=True)
 digest=sha(p)
 if before!=(p.stat().st_size,p.stat().st_mtime_ns):raise ValueError('MP4 changed during check')
 expected=status.get('output_sha256') or (status.get('media_info') or {}).get('sha256')
 if expected and digest!=expected:raise ValueError('MP4 hash differs from worker status')
 return {'sha256':digest,'bytes':before[0],'frames':count,'width':v['width'],'height':v['height'],'fps':fps,'full_decode':True,'audio':False,'remote_verified':status.get('upload_verification_state')=='verified'}
def save_copy(source,destroot,jobid,kind,record=None):
 if not SAFE.fullmatch(jobid) or kind not in ('preview','final'):raise ValueError('Invalid download identity')
 source=Path(source).resolve(strict=True);dest=Path(destroot).expanduser().resolve()/jobid;dest.mkdir(parents=True,exist_ok=True)
 digest=sha(source);target=dest/f'{jobid}_{kind}_{digest[:12]}.mp4'
 if target.exists():
  if sha(target)!=digest:raise ValueError('Existing download has different bytes; refusing overwrite')
  return target
 temp=target.with_suffix('.partial.mp4')
 try:
  shutil.copyfile(source,temp)
  if sha(temp)!=digest or sha(source)!=digest:raise ValueError('Download copy verification failed')
  os.replace(temp,target)
 finally:
  if temp.exists():temp.unlink()
 meta=dict(record or {},source_sha256=digest,download_sha256=digest,local_copy_verified=True,checked_at=time.time())
 target.with_suffix('.json').write_text(json.dumps(meta,indent=2),encoding='utf-8')
 return target
