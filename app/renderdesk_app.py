import os,sys,json,time,socket,subprocess,threading
from pathlib import Path
import tkinter as tk
import hidden_process
hidden_process.install(globals())
HOME=Path(__file__).resolve().parent; BASE=Path(os.environ['LOCALAPPDATA']);THREE=BASE/'RenderDeskThreeJS';PYTHON=str(Path(sys.executable).with_name('pythonw.exe'))
def load(p):
 try:return json.loads(p.read_text(encoding='utf-8-sig'))
 except (OSError,ValueError):return {}
def start(p,*args):return subprocess.Popen([PYTHON,str(p),*map(str,args)],cwd=p.parent)
def processes():
 cmd="Get-CimInstance Win32_Process | Where-Object {$_.Name -match '^pythonw?\\.exe$'} | Select ProcessId,CommandLine | ConvertTo-Json -Compress"
 try:
  v=json.loads(subprocess.check_output(['powershell','-NoProfile','-NonInteractive','-WindowStyle','Hidden','-Command',cmd],timeout=20).decode('utf-8-sig') or '[]');return v if isinstance(v,list) else [v]
 except Exception:return None
class App:
 def __init__(self):
  self.lock=socket.socket()
  try:self.lock.bind(('127.0.0.1',48253));self.lock.listen(1)
  except OSError:raise SystemExit(0)
  self.root=tk.Tk();self.root.title('RenderDesk');self.root.geometry('390x120');self.root.configure(bg='#101827');self.root.protocol('WM_DELETE_WINDOW',self.root.withdraw)
  self.label=tk.Label(self.root,text='Checking jobs',bg='#101827',fg='#e6edf4',font=('Segoe UI',16));self.label.pack(expand=True,fill='both')
  self.last_launch=0;self.seen=set();self.monitor=None;self.started=time.time();self.root.after(200,self.tick);self.root.mainloop()
 def tick(self):
  threading.Thread(target=self.check,daemon=True).start()
 def finish(self,text):
  self.label.configure(text=text);self.root.after(1800,self.root.withdraw);self.root.after(20000,self.tick)
 def check(self):
  try:
   c=load(THREE/'config.json');root=Path(c['local_workspace']);drive=Path(c['drive_root']);hb=load(root/'status/heartbeat_threejs.json');jid=hb.get('job_id');state=hb.get('state')
   pending=[]
   if drive.is_dir():
    for p in (drive/c.get('inbox_name','jobs_threejs')).glob('*/READY'):
     if load(root/'status'/(p.parent.name+'.json')).get('state')!='completed':pending.append(p.parent.name)
   ps=processes()
   if ps is None:self.root.after(0,lambda:self.finish('Job check unavailable'));return
   if not any('threejs_worker.py' in str(p.get('CommandLine') or '') for p in ps) and time.time()-self.last_launch>60:
    start(THREE/'threejs_worker.py');self.last_launch=time.time()
   active=bool(jid and state in ('rendering','validating','encoding','exporting_frames','syncing_to_drive','uploading','verifying','failed'))
   if active and jid not in self.seen and not any('monitor_v03.py' in str(p.get('CommandLine') or '') for p in ps):
    view={'engine':'threejs','local_workspace':str(root),'drive_root':str(drive),'active_worker_config':str(HOME/'threejs_monitor_worker.json'),'downloads_root':str(Path.home()/'Downloads/RenderDesk')}
    mc=dict(c,ffprobe_executable=str(Path(c['ffmpeg_executable']).with_name('ffprobe.exe')));(HOME/'threejs_monitor_worker.json').write_text(json.dumps(mc));target=HOME/'monitor_threejs_view.json';target.write_text(json.dumps(view));self.monitor=start(HOME/'monitor_v03.py',target);self.seen.add(jid)
   text='Render started, opening Monitor' if active else 'Jobs found, starting render' if pending else 'No jobs found' if drive.is_dir() else 'Drive unavailable, checking in background'
   self.root.after(0,lambda:self.finish(text))
  except Exception as e:
   with (HOME/'background_errors.log').open('a') as f:f.write(time.strftime('%Y-%m-%d %H:%M:%S')+' '+str(e)+'\n')
   self.root.after(0,lambda:self.finish('Job check unavailable'))
if __name__=='__main__':App()
