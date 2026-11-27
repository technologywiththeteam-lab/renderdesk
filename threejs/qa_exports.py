"""Additive offline QA exports. Never deletes or alters the master or render frames."""
import hashlib,json,subprocess,shutil,os
from pathlib import Path

def digest(p):
 h=hashlib.sha256()
 with open(p,'rb') as f:
  for b in iter(lambda:f.read(1048576),b''):h.update(b)
 return h.hexdigest()

def export_qa(master, output, ffmpeg='ffmpeg', ffprobe='ffprobe'):
 master=Path(master);output=Path(output);output.mkdir(parents=True,exist_ok=True)
 def probe(p):return json.loads(subprocess.check_output([str(ffprobe),'-v','error','-count_frames','-show_streams','-show_format','-of','json',str(p)]))
 def run(args):subprocess.run([str(ffmpeg),'-hide_banner','-loglevel','error','-y']+list(map(str,args)),check=True)
 original=probe(master);v=next(s for s in original['streams'] if s['codec_type']=='video');n=int(v['nb_read_frames']);fps=v['avg_frame_rate'];duration=float(v.get('duration',original['format']['duration']));limit=19_000_000
 # Two-pass ABR controls size without dropping frames. Retry lower if container overhead overshoots.
 proxy=output/'qa_proxy.mp4';bitrate=int((limit-500000)*8/duration)-128000
 for attempt in range(3):
  br=max(100000,int(bitrate*(.85**attempt)))
  common=['-i',master,'-map','0:v:0','-vf','scale=720:1280:force_original_aspect_ratio=decrease:force_divisible_by=2','-c:v','libx264','-preset','medium','-b:v',str(br),'-pix_fmt','yuv420p','-fps_mode','passthrough','-passlogfile',output/'pass']
  run(common+['-an','-pass','1','-f','null',os.devnull])
  run(common+['-map','0:a?','-c:a','aac','-b:a','128k','-pass','2','-movflags','+faststart',proxy])
  if proxy.stat().st_size<20_000_000:break
 else:raise RuntimeError('QA proxy remains above20MB')
 p=probe(proxy);pv=next(s for s in p['streams'] if s['codec_type']=='video')
 if int(pv['nb_read_frames'])!=n or pv['avg_frame_rate']!=fps:raise RuntimeError('QA proxy frame count/fps mismatch')
 if abs(float(pv.get('duration',p['format']['duration']))-duration)>0.001:raise RuntimeError('QA proxy duration mismatch')
 run(['-xerror','-i',proxy,'-f','null','-'])
 # Native samples must come from the master, never from the proxy.
 indices=sorted(set(round(i*(n-1)/15) for i in range(16)))
 for i,f in enumerate(indices):run(['-i',master,'-vf',f'select=eq(n\\,{f})','-frames:v','1','-fps_mode','vfr',output/f'native_{i:02d}_f{f:05d}.png'])
 run(['-i',master,'-vf',f'select=not(mod(n\\,{max(1,n//16)})),scale=216:-2,tile=4x4','-frames:v','1','-q:v','2',output/'contact_sheet.jpg'])
 report={'master_filename':master.name,'master_bytes':master.stat().st_size,'master_sha256':digest(master),'master_probe':original,'proxy_bytes':proxy.stat().st_size,'proxy_sha256':digest(proxy),'proxy_probe':p,'native_sample_frames':indices,'checks':{'proxy_exact_frame_count':True,'proxy_same_fps':True,'proxy_same_duration':True,'proxy_full_decode':True},'scope':'QA evidence only. Native samples do not replace full creative/audio review. No cleanup or approval.'}
 (output/'qa_manifest.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
 for f in output.glob('pass*'):f.unlink()
 return report

if __name__=='__main__':
 import argparse
 a=argparse.ArgumentParser();a.add_argument('master');a.add_argument('output');a.add_argument('--ffmpeg',default='ffmpeg');a.add_argument('--ffprobe',default='ffprobe');x=a.parse_args();export_qa(x.master,x.output,x.ffmpeg,x.ffprobe)
