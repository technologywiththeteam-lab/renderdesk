"""No console windows for background child commands on Windows."""
import os,subprocess

def options():
 if os.name!='nt':return {}
 si=subprocess.STARTUPINFO();si.dwFlags|=subprocess.STARTF_USESHOWWINDOW;si.wShowWindow=0
 return {'creationflags':subprocess.CREATE_NO_WINDOW,'startupinfo':si}

def install(module):
 # Wrap per-module subprocess use without changing process-wide subprocess functions.
 class Hidden:
  def __getattr__(self,name):
   fn=getattr(subprocess,name)
   if name not in ('Popen','run','call','check_call','check_output'):return fn
   def launch(*args,**kw):
    opts=options()
    if 'creationflags' in opts:opts['creationflags']|=kw.get('creationflags',0)
    for k,v in opts.items():kw[k]=v
    return fn(*args,**kw)
   return launch
 module['subprocess']=Hidden()
