import json,re,subprocess,zipfile,difflib,time
from pathlib import Path
import whisper
ROOT=Path(__file__).resolve().parent
FF=r'C:\Users\30869\AppData\Local\InkForgeSubtitleAligner\bin\ffmpeg.exe'
model=whisper.load_model(r'C:\Users\30869\AppData\Local\InkForgeSubtitleAligner\runtime\models\base.pt',device='cuda')
def norm(s):return ''.join(c.lower() for c in s if c.isalnum())
rows=[]
with zipfile.ZipFile(r'D:\速配音输出\Boss6-9.zip') as z:
 for num,boss in [(1,6),(2,7)]:
  ws=json.loads(z.read(f'{num:04}.word.json')); full='';owners=[]
  for w in ws:
   t=norm(w['Text']);full+=t;owners.extend([w]*len(t))
  for start in [300,900,1800,2700]:
   wav=ROOT/f'boss{boss}-{start}.wav'
   subprocess.run([FF,'-hide_banner','-loglevel','error','-ss',str(start),'-i',fr'D:\速配音输出\BOSS{boss}.mp3','-t','18','-ar','16000','-ac','1','-y',str(wav)],check=True)
   result=model.transcribe(str(wav),language='en',temperature=0,condition_on_previous_text=False,word_timestamps=True)
   heard='';asr_owners=[]
   for seg in result['segments']:
    for w in seg.get('words',[]):
     t=norm(w['word']);heard+=t;asr_owners.extend([w]*len(t))
   match=difflib.SequenceMatcher(None,heard,full,autojunk=False).find_longest_match(0,len(heard),0,len(full))
   points=[]
   for delta in [0,match.size//2,max(0,match.size-1)]:
    ai=match.a+delta;wi=match.b+delta
    if ai<len(asr_owners) and wi<len(owners):
     a=asr_owners[ai];w=owners[wi]
     points.append({'heard':a['word'],'word':w['Text'],'audio_seconds':round(start+a['start'],3),'json_seconds':w['AudioOffset']/1000,'json_minus_audio':round(w['AudioOffset']/1000-start-a['start'],3)})
   row={'boss':boss,'clip_start':start,'text':result['text'],'matched_chars':match.size,'points':points};rows.append(row)
   (ROOT/'audio-comparison.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
   print(json.dumps(row,ensure_ascii=False),flush=True)
