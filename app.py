"""Single-video preview/download service. Run behind HTTPS and restricted egress."""
import os, re, secrets, subprocess, sys, tempfile, time, threading, shutil, asyncio, signal, logging, json, math
from contextlib import asynccontextmanager, suppress
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, urlencode, urlunsplit, urljoin
from urllib.request import Request as HTTPRequest, build_opener, HTTPSHandler, HTTPRedirectHandler
from urllib.error import HTTPError, URLError
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from starlette.middleware.cors import CORSMiddleware

ROOT=Path(tempfile.mkdtemp(prefix="vixrola-media-",dir=os.environ.get("VIX_TEMP_DIR", tempfile.gettempdir())))
MAX=50*1024*1024
LOG=logging.getLogger("uvicorn.error")
DIAGNOSTIC_VERSION="2026-12-25-v9-share"
FORMAT_SELECTOR="bestvideo[ext=mp4][acodec=none]+bestaudio[ext=m4a]/best[ext=mp4][vcodec!=none][acodec!=none]"
# Pinterest HLS can describe its audio rendition with ext=mp4, not m4a.
PINTEREST_FORMAT_SELECTOR=FORMAT_SELECTOR+"/bestvideo[ext=mp4][acodec=none]+bestaudio[ext=mp4][vcodec=none]"
# Twitter HLS has the same MP4 audio rendition; native muxed MP4 is also allowed,
# but the final MP4 must pass signature, audio/video stream and duration verification.
TWITTER_FORMAT_SELECTOR=PINTEREST_FORMAT_SELECTOR+"/best[ext=mp4][protocol=https]"
TTL=600
LOCK=threading.Lock()
SLOTS=threading.BoundedSemaphore(2)
JOBS={}
RATE=defaultdict(deque)
PLATFORMS={
 "instagram": ({"www.instagram.com","instagram.com"}, r"/(?:p|reel|reels|tv)/[A-Za-z0-9_-]+/?", "Instagram"),
 "facebook": ({"www.facebook.com","facebook.com","m.facebook.com"}, r"/(?:watch/?|reel/[0-9]+/?|[A-Za-z0-9_.-]+/videos/[0-9]+/?|share/r/[A-Za-z0-9_-]+/?)", "facebook,facebook:reel"),
 "pinterest": ({"www.pinterest.com","pinterest.com"}, r"/pin/(?:[A-Za-z0-9_-]+--)?[0-9]+/?", "Pinterest"),
 "tiktok": ({"www.tiktok.com","tiktok.com"}, r"/@[A-Za-z0-9_.-]+/video/[0-9]+/?", "TikTok"),
 "twitter": ({"x.com","www.x.com","twitter.com","www.twitter.com","mobile.twitter.com"}, r"/(?:[A-Za-z0-9_]+|i/web)/status/[0-9]+(?:/video/[1-4])?/?", "twitter"),
}
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def resolve_facebook_share(raw):
    """Resolve a public Facebook share link using bounded, same-domain HTTP redirects."""
    opener=build_opener(HTTPSHandler(), NoRedirect())
    current=raw
    redirects={301,302,303,307,308}
    blocked={401,403,429,451}
    seen=set()
    def request_location(url,method):
        try:
            with opener.open(HTTPRequest(url,method=method),timeout=6) as response:
                return response.getcode(),response.headers.get("Location")
        except HTTPError as error:
            return error.code,error.headers.get("Location") if error.code in redirects else None
        except (URLError,TimeoutError,OSError):
            return 0,None
    for _ in range(4):
        try:
            u=urlsplit(current)
            safe=(u.scheme=="https" and u.hostname in PLATFORMS["facebook"][0]
                  and not u.username and not u.password and not u.port
                  and not any(ord(c)<33 or c=="\\" for c in current))
        except ValueError:
            safe=False
        if not safe or current in seen:
            LOG.info("facebook_share_resolution stopped reason=invalid_destination_or_loop")
            break
        seen.add(current)
        if re.fullmatch(r"/reel/[0-9]+/?",u.path):
            return urlunsplit(("https",u.hostname,u.path,"",""))
        if not re.fullmatch(r"/share/r/[A-Za-z0-9_-]+/?",u.path):
            LOG.info("facebook_share_resolution stopped reason=non_reel_destination")
            break
        code,location=request_location(current,"HEAD")
        # Some public share endpoints don't implement HEAD. A normal GET is
        # allowed only if HEAD was successful or explicitly unsupported.
        # Never retry a permission/rate-limit error or follow a login wall.
        if code in (200,204,405,501) and not location:
            code,location=request_location(current,"GET")
        if code in blocked:
            LOG.info("facebook_share_resolution stopped status=%s reason=access_restricted",code)
            raise HTTPException(422,"Facebook did not allow public share-link resolution. Use the direct Reel link.")
        if code not in redirects or not location:
            LOG.info("facebook_share_resolution stopped status=%s reason=no_public_redirect",code)
            break
        current=urljoin(current,location)
        # Validate the final numbered Reel immediately, including on the last hop.
        try:
            target=urlsplit(current)
            if (target.scheme=="https" and target.hostname in PLATFORMS["facebook"][0]
                and not target.username and not target.password and not target.port
                and not any(ord(c)<33 or c=="\\" for c in current)
                and re.fullmatch(r"/reel/[0-9]+/?",target.path)):
                return urlunsplit(("https",target.hostname,target.path,"",""))
        except ValueError:
            break
    raise HTTPException(422,"Facebook share link could not be resolved to a Reel. Open it in Facebook and copy the direct Reel link.")
@asynccontextmanager
async def lifespan(_):
    async def janitor():
        while True:
            await asyncio.sleep(30)
            with LOCK: clean()
    task=asyncio.create_task(janitor())
    try: yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError): await task
        with LOCK:
            for folder,_,_ in JOBS.values():shutil.rmtree(folder,ignore_errors=True)
            JOBS.clear()
        shutil.rmtree(ROOT,ignore_errors=True)
app=FastAPI(lifespan=lifespan,title="Vixrola video service",docs_url=None,redoc_url=None,openapi_url=None)
app.add_middleware(CORSMiddleware,allow_origins=["https://vixrola.com","https://www.vixrola.com","https://fbgt.vdzip.com"],allow_methods=["POST","GET"],allow_headers=["Content-Type"],allow_credentials=False)
class Input(BaseModel):
    url: str = Field(max_length=2048)
    platform: str = Field(default="",max_length=10)
    permission: bool

def validate(raw, expected=""):
    if not raw or any(ord(c)<33 or c=="\\" for c in raw):
        raise HTTPException(400,"Invalid video link.")
    try:
        u=urlsplit(raw)
        if u.scheme!="https" or u.username or u.password or u.port or not u.hostname:
            raise ValueError()
    except ValueError:
        raise HTTPException(400,"Use a valid HTTPS video link.")
    for name,(hosts,pattern,extractor) in PLATFORMS.items():
        if u.hostname in hosts:
            if expected and name!=expected:
                raise HTTPException(400,"Link does not match this platform.")
            if not re.fullmatch(pattern,u.path):
                raise HTTPException(400,"Use a link to one video, not a profile or playlist.")
            if name=="facebook" and u.path.startswith("/share/r/"):
                return name,extractor,resolve_facebook_share(urlunsplit(("https",u.hostname,u.path,"","")))
            if name=="facebook" and u.path.rstrip("/") in ("/watch","") and not re.search(r"(?:^|&)v=[0-9]+(?:&|$)",u.query):
                raise HTTPException(400,"Use a Facebook video link.")
            query = ""
            if name=="facebook" and u.path.rstrip("/") == "/watch":
                ids=parse_qs(u.query).get("v",[])
                if len(ids)!=1 or not ids[0].isdigit():
                    raise HTTPException(400,"Invalid Facebook video ID.")
                query=urlencode({"v":ids[0]})
            host = {"pinterest":"www.pinterest.com","tiktok":"www.tiktok.com"}.get(name,u.hostname)
            return name,extractor,urlunsplit(("https",host,u.path,query,""))
    raise HTTPException(400,"Unsupported platform.")

def clean():
    now=time.monotonic()
    for token,(folder,_,expiry) in list(JOBS.items()):
        if expiry<=now:
            JOBS.pop(token,None); shutil.rmtree(folder,ignore_errors=True)
    for ip,q in list(RATE.items()):
        while q and now-q[0]>=60:q.popleft()
        if not q: RATE.pop(ip,None)

def rate(ip):
    with LOCK:
        clean()
        q=RATE[ip]
        if len(q)>=4 or len(JOBS)>=30:
            raise HTTPException(429,"Service is busy. Try again shortly.")
        q.append(time.monotonic())

def diagnostic_reason(output, returncode, missing=False):
    """Classify locally; never log raw extractor output, URLs, or account data."""
    message=output.lower()
    checks=[
        ("access_restricted",("login required","log in","login is required","private video","not available in your country","http error 403","forbidden","captcha")),
        ("rate_limited",("http error 429","too many requests","rate limit")),
        ("size_limit",("larger than max-filesize","exceeds max","file is larger","maximum file size")),
        ("duration_or_live_filter",("does not pass filter","does not pass the filter","doesn't pass filter","does not pass the match filter","filtered out","duration <= 600")),
        ("unsupported_format",("requested format is not available","no video formats","no suitable formats","no matching formats")),
        ("unavailable",("video unavailable","not available","no video could be found","content is not available")),
        ("network_error",("timed out","connection reset","unable to download webpage","unable to download json","network error")),
    ]
    for code,patterns in checks:
        if any(pattern in message for pattern in patterns):
            return code
    if missing:
        return "no_output_file"
    return "extractor_failed" if returncode else "unknown"

def verified_duration(file):
    """The platform may omit duration. Enforce limit on actual downloaded media."""
    try:
        check=subprocess.run(["ffprobe","-v","error","-protocol_whitelist","file,pipe",
            "-show_entries","format=duration:stream=codec_type,duration",
            "-of","json","-i",str(file)],capture_output=True,timeout=8,check=True)
        result=json.loads(check.stdout)
        duration=float(result["format"]["duration"])
        if not math.isfinite(duration) or not 0<duration<=600:
            raise ValueError("duration out of range")
        types={item.get("codec_type") for item in result.get("streams",[])}
        if not {"video","audio"}.issubset(types):
            raise ValueError("missing video or audio")
        for stream in result["streams"]:
            value=stream.get("duration")
            if value not in (None,"N/A"):
                length=float(value)
                if not math.isfinite(length) or length<0 or length>600:
                    raise ValueError("stream duration out of range")
        return duration
    except (OSError,subprocess.SubprocessError,ValueError,KeyError,TypeError):
        LOG.warning("vixrola_extract reason=media_verification_failed")
        raise HTTPException(422,{"message":"Video duration or format could not be verified within the supported limits.","reason":"media_verification_failed"})

def extract(url, extractor, folder):
    # No cookies, credentials, proxies, impersonation, arbitrary extractors, user flags, or access bypass.
    dest=str(Path(folder)/"video.%(ext)s")
    cmd=[sys.executable,"-m","yt_dlp","--ignore-config","--no-playlist",
         "--use-extractors",extractor,"--max-downloads","1",
         "--socket-timeout","8","--retries","0","--fragment-retries","0",
         "--extractor-retries","0","--max-filesize","50M",
         "--match-filters","!is_live & duration <=? 600",
         "--format",{"Pinterest":PINTEREST_FORMAT_SELECTOR,"twitter":TWITTER_FORMAT_SELECTOR}.get(extractor,FORMAT_SELECTOR),"--merge-output-format","mp4",
         "--downloader","native","--no-progress","--no-mtime","--no-simulate","--output",dest,"--",url]
    env={k:v for k,v in os.environ.items() if k in ("PATH","LANG","LC_ALL","SYSTEMROOT","SSL_CERT_FILE","SSL_CERT_DIR")}
    try:
        with tempfile.TemporaryFile() as diagnostic:
            with subprocess.Popen(cmd,stdout=diagnostic,stderr=subprocess.STDOUT,env=env,start_new_session=True) as proc:
                started=time.monotonic()
                while proc.poll() is None:
                    total=sum(p.stat().st_size for p in Path(folder).iterdir() if p.is_file())
                    if time.monotonic()-started>65 or total>MAX or os.fstat(diagnostic.fileno()).st_size>262144:
                        os.killpg(proc.pid,signal.SIGKILL);proc.wait()
                        LOG.warning("vixrola_extract reason=resource_limit extractor=%s",extractor)
                        raise HTTPException(422,"Video exceeded the time or size limit.")
                    time.sleep(.2)
                returncode=proc.returncode
            diagnostic.seek(max(0,os.fstat(diagnostic.fileno()).st_size-32768))
            detail=diagnostic.read(32768).decode("utf-8","replace")
        file=Path(folder)/"video.mp4"
        # A single completed yt-dlp download may exit 101 at --max-downloads 1.
        # Never accept missing or oversized files; MP4 signature and stream verification still run below.
        if returncode not in (0,101) or not file.is_file() or not 0<file.stat().st_size<=MAX:
            reason=diagnostic_reason(detail,returncode,missing=not file.is_file())
            LOG.warning("vixrola_extract reason=%s extractor=%s exit_code=%s",reason,extractor,returncode)
            raise HTTPException(422,{"message":"No supported MP4 was returned.","reason":reason})
    except OSError:
        LOG.warning("vixrola_extract reason=engine_unavailable extractor=%s",extractor)
        raise HTTPException(503,"Download engine is unavailable.")
    with file.open("rb") as f:
        if f.read(12)[4:8]!=b"ftyp":
            LOG.warning("vixrola_extract reason=invalid_mp4 extractor=%s",extractor)
            raise HTTPException(422,"Invalid MP4 output.")
    duration=verified_duration(file)
    LOG.info("vixrola_extract success extractor=%s bytes=%s duration=%s",extractor,file.stat().st_size,duration)
    return file

@app.get("/api/health")
def health():
    return {"status":"ok","diagnostic_version":DIAGNOSTIC_VERSION,"platforms":list(PLATFORMS),"max_mb":50,"downloads_enabled":os.environ.get("VIX_ENABLE_DOWNLOADS")=="1"}

@app.post("/api/prepare")
def prepare(body:Input,request:Request):
    if not body.permission:
        raise HTTPException(400,"Only download content you own or are permitted to save.")
    platform,extractor,url=validate(body.url,body.platform)
    if os.environ.get("VIX_ENABLE_DOWNLOADS")!="1":
        raise HTTPException(503,"Downloads are not enabled on this server.")
    rate(request.client.host if request.client else "unknown")
    if not SLOTS.acquire(False):
        raise HTTPException(429,"Service is busy. Try again shortly.")
    folder=Path(tempfile.mkdtemp(prefix="job-",dir=ROOT))
    committed=False
    try:
        file=extract(url,extractor,folder)
        token=secrets.token_urlsafe(24)
        with LOCK:
            JOBS[token]=(folder,platform,time.monotonic()+TTL)
        committed=True
        return {"platform":platform,"format":"MP4","bytes":file.stat().st_size,
                "download_path":"/api/file/"+token,"expires_in":TTL}
    finally:
        if not committed:shutil.rmtree(folder,ignore_errors=True)
        SLOTS.release()

@app.get("/api/file/{token}")
def get_file(token:str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{32}",token):
        raise HTTPException(404,"File expired or not found.")
    with LOCK:
        clean()
        entry=JOBS.pop(token,None)
    if entry is None:raise HTTPException(404,"File expired or not found.")
    folder,platform,_=entry
    return FileResponse(folder/"video.mp4",media_type="video/mp4",filename=f"vixrola-{platform}.mp4",
                        headers={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff"},
                        background=BackgroundTask(shutil.rmtree,folder,ignore_errors=True))

@app.middleware("http")
async def protect(request,call_next):
    if request.url.path.startswith("/api/"):
        if request.method=="POST" and (not request.headers.get("content-length","").isdigit() or int(request.headers.get("content-length","0"))>5000):
            from fastapi.responses import JSONResponse
            return JSONResponse({"detail":"Request body too large."},status_code=413)
        if request.method=="POST" and request.headers.get("origin") not in (None,"https://vixrola.com","https://www.vixrola.com","https://fbgt.vdzip.com") and not (os.environ.get("VIX_LOCAL_TEST")=="1" and request.headers.get("origin","").startswith("http://127.0.0.1:")):
            from fastapi.responses import JSONResponse
            return JSONResponse({"detail":"Origin not allowed."},status_code=403)
        response=await call_next(request)
        response.headers["Cache-Control"]="no-store"
        response.headers["X-Content-Type-Options"]="nosniff"
        return response
    return await call_next(request)



