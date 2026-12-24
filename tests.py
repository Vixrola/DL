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

if __name__=="__main__": unittest.main()
