import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
import app

class API(unittest.TestCase):
    def setUp(self):
        app.RATE.clear()
        self.client=TestClient(app.app)
    def test_health_and_disabled(self):
        response=self.client.get("/api/health")
        self.assertEqual(response.status_code,200)
        self.assertEqual(set(response.json()["platforms"]),{"facebook","instagram"})
        self.assertFalse(response.json()["downloads_enabled"])
        with patch.object(app,"extract",side_effect=AssertionError("extract must stay disabled")):
            self.assertEqual(self.client.post("/api/prepare",json={"url":"https://www.instagram.com/reel/TEST123/","platform":"instagram","permission":True}).status_code,503)
    def test_validation(self):
        for platform,url in (("instagram","https://www.instagram.com/reel/TEST123/"),("facebook","https://www.facebook.com/watch?v=12345")):
            self.assertEqual(app.validate(url,platform)[0],platform)
        for url in ("https://127.0.0.1/a","https://instagram.com.attacker.example/reel/abc","https://www.instagram.com/creator/"):
            with self.assertRaises(app.HTTPException): app.validate(url)
        with self.assertRaises(app.HTTPException): app.validate("https://x.com/user/status/123")
    def test_permission(self):
        response=self.client.post("/api/prepare",json={"url":"https://www.facebook.com/reel/12345/","permission":False})
        self.assertEqual(response.status_code,400)
    def test_separate_video_audio_selected_before_unknown_combined(self):
        import yt_dlp
        formats=[
            {"format_id":"audio","url":"https://example.invalid/audio.m4a","ext":"m4a","vcodec":"none","acodec":"mp4a","protocol":"https"},
            {"format_id":"unknown","url":"https://example.invalid/unknown.mp4","ext":"mp4","vcodec":None,"acodec":None,"protocol":"https"},
            {"format_id":"video","url":"https://example.invalid/video.mp4","ext":"mp4","vcodec":"avc1","acodec":"none","protocol":"https"}]
        with yt_dlp.YoutubeDL({"quiet":True}) as ydl:
            chosen=list(ydl.build_format_selector(app.FORMAT_SELECTOR)({"formats":formats,"has_merged_format":False,"incomplete_formats":False}))
        self.assertEqual({item["format_id"] for item in chosen[0]["requested_formats"]},{"video","audio"})
    def test_facebook_share_redirect_guard(self):
        from urllib.error import HTTPError
        class FakeOpener:
            def __init__(self,location):self.location=location
            def open(self,request,timeout):
                raise HTTPError(request.full_url,302,"Redirect",{"Location":self.location},None)
        share="https://www.facebook.com/share/r/1axXPqCm3K/"
        with patch.object(app,"build_opener",return_value=FakeOpener("/reel/1510900087577415/")):
            self.assertEqual(app.validate(share,"facebook")[2],"https://www.facebook.com/reel/1510900087577415/")
        with patch.object(app,"build_opener",return_value=FakeOpener("http://127.0.0.1/private")):
            with self.assertRaises(app.HTTPException):app.validate(share,"facebook")

if __name__=="__main__": unittest.main()

