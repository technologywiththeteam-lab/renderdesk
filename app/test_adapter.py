import sys,types,tempfile,json,time,unittest
from pathlib import Path
if sys.platform!='win32':
 tk=types.ModuleType('tkinter');tk.ttk=types.ModuleType('tkinter.ttk');sys.modules['tkinter']=tk;sys.modules['tkinter.ttk']=tk.ttk
from monitor_v03 import Model
class Tests(unittest.TestCase):
 def test_zero_range_and_merge(self):
  with tempfile.TemporaryDirectory() as t:
   p=Path(t);w=p/'local';d=p/'drive';(w/'status').mkdir(parents=True);jid='DEMO_THREEJS_V01';j=d/'jobs_threejs'/jid;j.mkdir(parents=True)
   (j/'job.json').write_text(json.dumps(dict(fps=24,frame_start=0,frame_end=9,resolution_x=1080,resolution_y=1920)))
   (w/'status'/'heartbeat_threejs.json').write_text(json.dumps(dict(job_id=jid)))
   status=dict(job_id=jid,state='rendering',frames_completed=1,frames_total=10,current_stage='frame 0')
   (w/'status'/(jid+'.json')).write_text(json.dumps(status))
   f=w/'jobs'/jid/'frames';f.mkdir(parents=True);(f/(jid+'_0000.png')).write_bytes(b'\x89PNG\r\n\x1a\n'+(13).to_bytes(4,'big')+b'IHDR'+(1080).to_bytes(4,'big')+(1920).to_bytes(4,'big'))
   m=Model(dict(local_workspace=str(w),drive_root=str(d)));r=m.refresh()
   self.assertEqual(r['render_count'],1);self.assertEqual(r['frame_number'],0);self.assertEqual(m.last_valid_status['fps'],24);self.assertFalse(r['cloud_verified']);self.assertEqual(r['delivery_steps'],0)
   status.update(state='completed',output_sha256='123');(w/'status'/(jid+'.json')).write_text(json.dumps(status));(w/'status'/(jid+'.cloud_verified.json')).write_text(json.dumps(dict(sha256='wrong',cloud_download_verified=True)))
   r=m.refresh();self.assertFalse(r['cloud_verified']);self.assertEqual(r['delivery_steps'],2)
   (w/'status'/(jid+'.cloud_verified.json')).write_text(json.dumps(dict(sha256='123',cloud_download_verified=True)));r=m.refresh();self.assertTrue(r['cloud_verified']);self.assertEqual(r['delivery_steps'],2)
   (w/'status'/(jid+'.cloud_verified.json')).write_text(json.dumps(dict(sha256='123',verification_method='drive_size_mtime_and_mounted_sha256',size_mtime_mounted_sha256_verified=True)));r=m.refresh();self.assertTrue(r['cloud_verified']);self.assertIn('no cloud MD5',r['remote'])
if __name__=='__main__':unittest.main()
