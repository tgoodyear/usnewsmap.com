"""Crops for the check by eye: 40 judged passages, 20 of each verdict, drawn by hash; the sheet doesn't show the verdict or the reader.
Run in the working directory that holds runs/, pages/ and wpr/; writes eye/."""
import json,os,sys,hashlib,collections
sys.path[:0]=[os.path.dirname(os.path.abspath(__file__))]
import edlib
from PIL import Image,ImageDraw,ImageFont
from score_pages import words
from invented import coder
Image.MAX_IMAGE_PIXELS=None; os.makedirs("eye",exist_ok=True)
h=lambda s:hashlib.sha256(("frontier-eye:"+s).encode()).hexdigest()
ref={json.loads(l)["id"]:json.loads(l) for l in open("runs/scored-check/claude-opus-5-6.low.jsonl")}
C=[r for r in map(json.loads,open("wpr/scored/checked.jsonl")) if r["arm"][0]!="_" and ref[r["id"]].get("stop")!="refusal"]
seen=set();U=[]
for r in sorted(C,key=lambda r:h(r["id"]+r["arm"]+r["run"])):
    if (r["id"],r["run"]) in seen: continue
    seen.add((r["id"],r["run"]));U.append(r)
D=[r for r in U if r["printed"]][:20]+[r for r in U if not r["printed"]][:20]; D.sort(key=lambda r:h("order"+r["id"]+r["run"]))
P={r["id"]:r for r in map(json.loads,open("pages/scored/pages.jsonl"))}
B=collections.defaultdict(list)
for d,a in (("as","low"),("strips","medium")):
    T={r["id"]:r["text"] or "" for r in map(json.loads,open(f"runs/scored-{d}/claude-haiku-5-5.{a}.jsonl"))}
    for r in map(json.loads,open(f"pages/scored/{d}/refs.jsonl")): B[r["id"].split("#")[0]].append((r["box"]," ".join(words(T.get(r["id"],"")))))
import glob
texts=collections.defaultdict(list)
for f in glob.glob("runs/scored-page/claude-*.jsonl"):
    for r in map(json.loads,open(f)): texts[r["id"]].append(" ".join(words(r["text"] or "")))
from score_pages import load
import whole
for k in ("cut","whole"):
    for i,v in load("blocks",f"wpr/scored/tess/{k}",None,"scored").items(): texts[i].append(" ".join(words(v[0])))
F=ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",22)
key=[]
for n,r in enumerate(D,1):
    p=P[r["id"]]; run=r["run"]; ctx=[run]
    for t in texts[r["id"]]+[t for _,t in B[r["id"]]]:
        j=t.find(run)
        if j>=0: ctx.append(t[max(0,j-160):j]);ctx.append(t[j+len(run):j+len(run)+160])
    best=None
    for q in ctx:
        if len(q)<25: continue
        for box,t in B[r["id"]]+[(l["box"]," ".join(words(l["text"]))) for g in p["regions"] for l in g["lines"] if len(l["text"])>30]:
            if len(t)<20: continue
            c=coder(); a,b=(q,t) if len(q)<=len(t) else (t,q); e=edlib.align(c(a),c(b),mode="HW",task="locations"); s=e["editDistance"]/len(a)+(0 if q==run else .02)
            if best is None or s<best[0]:
                frac=e["locations"][0][0]/max(1,len(t)) if len(q)<=len(t) else .5; best=(s,box,frac)
    s,b,fr=best; im=Image.open(p["image"]).convert("L"); sx=im.width/p["w"]; b=[v*sx for v in b]
    y=b[1]+fr*(b[3]-b[1]); lh=im.height/140; x0,x1=b[0]-60,b[2]+60; c=im.crop((max(0,int(x0)),max(0,int(y-9*lh)),min(im.width,int(x1)),min(im.height,int(y+9*lh))))
    k=min(1.6,1400/c.width,900/c.height); c=c.resize((int(c.width*k),int(c.height*k)),Image.LANCZOS)
    O=Image.new("L",(1400,c.height+70),255); O.paste(c,(0,65)); d=ImageDraw.Draw(O); d.text((4,4),f"{n}. [{r['id'][:2]}] {run[:105]}",font=F,fill=0); d.text((4,32),run[105:215],font=F,fill=0)
    O.save(f"eye/{n:02}.png"); key.append(dict(n=n,loc=round(s,2),**r))
json.dump(key,open("eye/key.json","w"),ensure_ascii=False)
print([(k["n"],k["loc"]) for k in key])
# montages
fs=[Image.open(f"eye/{n:02}.png") for n in range(1,41)]
m=0;cur=[];H=0
def flush():
    global cur,H,m
    O=Image.new("L",(1400,H),255);y=0
    for i in cur:O.paste(i,(0,y));y+=i.height
    O.save(f"eye/m{m}.png");m+=1;cur=[];H=0
for i in fs:
    if cur and H+i.height>1700: flush()
    cur.append(i);H+=i.height
flush();print(m)
