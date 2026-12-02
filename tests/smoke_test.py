# Test di Fase 3 dentro il container editing-hermes:  docker exec -i editing-hermes python - < test-fase3.py
import httpx, json, os, subprocess, time
B = "http://localhost:8000"
src = "/media/input/TEST_testsrc.mp4"; mus = "/media/musica/TEST_sine.mp3"
subprocess.run(["ffmpeg","-y","-loglevel","error",
  "-f","lavfi","-i","testsrc2=s=1920x1080:r=30:d=20",
  "-f","lavfi","-i","smptebars=s=1920x1080:r=30:d=20",
  "-f","lavfi","-i","mandelbrot=s=1920x1080:r=30,trim=duration=20",
  "-f","lavfi","-i","sine=frequency=440:duration=60",
  "-filter_complex","[0:v][1:v][2:v]concat=n=3:v=1:a=0,format=yuv420p[v]",
  "-map","[v]","-map","3:a","-c:v","libx264","-preset","ultrafast","-c:a","aac","-shortest",src],check=True)
subprocess.run(["ffmpeg","-y","-loglevel","error","-f","lavfi","-i","sine=frequency=660:duration=10","-c:a","libmp3lame",mus],check=True)
t=time.time(); r=httpx.post(B+"/produce",json={"count":1,"source":"TEST_testsrc.mp4"},timeout=1800).json()
print("produce", round(time.time()-t,1),"s", json.dumps(r)[:600])
it=r["items"][0]
p=json.loads(subprocess.run(["ffprobe","-v","error","-show_entries","stream=codec_name,width,height,r_frame_rate:format=duration,size","-of","json",it["file"]],capture_output=True,text=True).stdout)
print("ffprobe", json.dumps(p))
subprocess.run(["ffmpeg","-y","-loglevel","error","-ss","3","-i",it["file"],"-frames:v","1","-vf","scale=360:640","/media/scartati/TEST_frame.jpg"])
t=time.time(); tx=httpx.post(B+"/texts",json={"id":it["id"]},timeout=120).json()
print("texts", round(time.time()-t,1),"s", json.dumps(tx, ensure_ascii=False))
print("move", httpx.post(B+"/move",json={"id":it["id"],"to":"scartati"}).json())
os.remove(src); os.remove(mus)
print("health", httpx.get(B+"/health").json())
