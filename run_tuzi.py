import asyncio
import difflib
import http.server
import json
import os
import re
import signal
import socketserver
import sys
import threading
import time
import warnings
import queue
import tempfile
import random
import base64
from groq import Groq
from torch import mode
import websockets

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=UserWarning)

import pygame
import edge_tts
from elevenlabs import VoiceSettings
from elevenlabs.client import ElevenLabs

from PyQt5.QtCore import (
    QEasingCurve,
    QObject,
    QPoint,
    QPropertyAnimation,
    Qt,
    QUrl,
    pyqtSignal,
    pyqtSlot,
)
from PyQt5.QtWebChannel import QWebChannel
from PyQt5.QtWebEngineWidgets import QWebEngineSettings, QWebEngineView, QWebEngineProfile
from PyQt5.QtWidgets import QApplication, QMainWindow

import ai_tools
import screen_vision
import avatar_motion
import config
import discord_voice_bot
import pc_controller
from stt_engine import STTEngine
import teach_language

from openai import OpenAI
from groq import Groq


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PORT = getattr(config, "HTTP_PORT", 8080)
MEMORY_FILE = os.path.join(BASE_DIR, "tuzi_memory.json")

signal.signal(signal.SIGINT, signal.SIG_DFL)
speech_lock = threading.Lock()
input_queue = queue.Queue()

tuzi_location = "PC"
hp_mode = "text"
ws_clients = set()
ws_loop = None

if not getattr(config, "OPENROUTER_API_KEY", "") or config.OPENROUTER_API_KEY == "MASUKKAN_OPENROUTER_API_KEY_ANDA_DISINI":
    print("[ERROR] OPENROUTER_API_KEY belum disetel di config.py! Daftar di openrouter.ai")
    sys.exit(1)

llm_client = OpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=config.OPENROUTER_API_KEY,
)

ACTIVE_MODEL = "deepseek/deepseek-chat-v3-0324"
# Roleplay-friendly OpenRouter fallbacks if DeepSeek's upstream safety filter blocks a prompt:
# ACTIVE_MODEL = "nousresearch/hermes-3-llama-3.1-70b"
# ACTIVE_MODEL = "sao10k/l3.3-euryale-70b"
class QuietHTTPHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=BASE_DIR, **kwargs)
        
    def log_message(self, format, *args):
        pass

def start_local_server():
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(("", PORT), QuietHTTPHandler) as httpd:
        httpd.serve_forever()

def broadcast_dimension_state():
    if ws_loop and ws_clients:
        state_msg = json.dumps({
            "type": "STATE_UPDATE",
            "is_current_active": (tuzi_location == "HP"),
            "active_device": tuzi_location.lower()
        })
        for client in ws_clients:
            asyncio.run_coroutine_threadsafe(client.send(state_msg), ws_loop)

def broadcast_to_hp(data_dict):
    if ws_loop and ws_clients:
        message = json.dumps(data_dict)
        for client in ws_clients:
            asyncio.run_coroutine_threadsafe(client.send(message), ws_loop)

async def ws_handler(websocket):
    global tuzi_location, hp_mode
    ws_clients.add(websocket)
    print(f"\n[Sistem] Portal Dimensi Web terhubung!")
    
    await websocket.send(json.dumps({
        "type": "STATE_UPDATE",
        "is_current_active": (tuzi_location == "HP"),
        "active_device": tuzi_location.lower()
    }))
    
    try:
        async for message in websocket:
            try:
                data = json.loads(message)
                if data.get("type") == "USER_SPEECH":
                    teks = data.get("text")
                    print(f"[WEB MIC] Zak: {teks}")
                    input_queue.put(f"[VIA_HP] {teks}")
                    
                elif data.get("type") == "TELEPORT_COMMAND":
                    print(f"[Sistem] Zak memanggil Tuzi ke dimensi Web!")
                    tuzi_location = "HP"
                    if 'bridge' in globals():
                        bridge.visibility_signal.emit(False)
                    broadcast_dimension_state()
                    
                elif data.get("type") == "chat":
                    teks = data.get("text")
                    hp_mode = data.get("mode", "text")
                    tuzi_location = "HP"
                    print(f"[HP - {hp_mode.upper()}] Zak: {teks}")
                    input_queue.put(f"[VIA_HP] {teks}")
                    broadcast_dimension_state()
            except json.JSONDecodeError:
                pass
    except websockets.exceptions.ConnectionClosed:
        pass
    finally:
        ws_clients.remove(websocket)
        print(f"\n[Sistem] Portal Dimensi Web terputus.")

async def run_ws_server():
    async with websockets.serve(ws_handler, "0.0.0.0", 8765):
        print("[Sistem] Tuzi WebSocket Portal terbuka di port 8765")
        await asyncio.Future()

def start_websocket_server():
    global ws_loop
    ws_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(ws_loop)
    ws_loop.run_until_complete(run_ws_server())

class AvatarSignalBridge(QObject):
    mouth_signal = pyqtSignal(float)
    move_signal = pyqtSignal(str)
    action_signal = pyqtSignal(str)
    subtitle_signal = pyqtSignal(str)
    expression_signal = pyqtSignal(str)
    timer_signal = pyqtSignal(int) 
    visibility_signal = pyqtSignal(bool)
    teach_mode_signal = pyqtSignal(bool)

    @pyqtSlot(str)
    def start_ptt(self, lang_code: str):
        teach_language.ptt_recorder.start_recording(lang_code)

    @pyqtSlot()
    def stop_ptt(self):
        teach_language.ptt_recorder.stop_recording()

    @pyqtSlot()
    def exit_teach_ui(self):
        input_queue.put("exit teach mode")

class TransparentAvatarWindow(QMainWindow):
    def __init__(self, bridge):
        super().__init__()
        self.bridge = bridge
        self.drag_position = None

        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.SubWindow | Qt.Tool
        )

        self.webview = QWebEngineView(self)
        profile = QWebEngineProfile.defaultProfile()
        profile.clearHttpCache()
        profile.setHttpCacheType(QWebEngineProfile.NoCache)
        self.webview.setAttribute(Qt.WA_TranslucentBackground, True)
        self.webview.page().setBackgroundColor(Qt.transparent)
        self.webview.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setCentralWidget(self.webview)

        settings = self.webview.page().settings()
        settings.setAttribute(QWebEngineSettings.LocalContentCanAccessRemoteUrls, True)
        settings.setAttribute(QWebEngineSettings.LocalContentCanAccessFileUrls, True)
        settings.setAttribute(QWebEngineSettings.WebGLEnabled, True)
        settings.setAttribute(QWebEngineSettings.Accelerated2dCanvasEnabled, True)
        self.webview.setZoomFactor(1.0)

        self.channel = QWebChannel()
        self.channel.registerObject("bridge", self.bridge)
        self.webview.page().setWebChannel(self.channel)

        self.bridge.mouth_signal.connect(self.update_mouth_in_web)
        self.bridge.move_signal.connect(self.smooth_move_to)
        self.bridge.action_signal.connect(self.execute_motion_action)
        self.bridge.subtitle_signal.connect(self.update_subtitle_in_web)
        self.bridge.expression_signal.connect(self.update_expression_in_web)
        self.bridge.timer_signal.connect(self.update_timer_in_web) 
        self.bridge.visibility_signal.connect(self.setVisible)
        self.bridge.teach_mode_signal.connect(lambda active: teach_language.apply_window_state(self, active))

        self.webview.loadFinished.connect(self.inject_subtitle_system)
        timestamp = int(time.time())
        self.webview.load(QUrl(f"http://127.0.0.1:{PORT}/Assets/viewer/index.html?v={timestamp}"))
        
        self.resize(600, 1300)

        screen_geo = QApplication.primaryScreen().geometry()
        w, h = self.width(), self.height()
        self.move(screen_geo.width() - w, screen_geo.height() - h - 45)

        self.anim = QPropertyAnimation(self, b"pos")
        self.anim.setDuration(900)
        self.anim.setEasingCurve(QEasingCurve.OutCubic)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.drag_position = event.globalPos() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if event.buttons() == Qt.LeftButton and self.drag_position:
            self.move(event.globalPos() - self.drag_position)
            event.accept()

    def mouseReleaseEvent(self, event):
        self.drag_position = None
        event.accept()

    def inject_subtitle_system(self):
        js_init = """
        (function() {
            if (document.getElementById('tuzi-subtitle-box')) return;
            let style = document.createElement('style');
            style.innerHTML = `
                #tuzi-subtitle-box {
                    position: fixed;
                    top: 20px;
                    left: 50%;
                    transform: translateX(-50%) translateY(-10px) scale(0.95);
                    width: 88%;
                    max-width: 420px;
                    background: rgba(18, 18, 28, 0.92);
                    backdrop-filter: blur(12px);
                    -webkit-backdrop-filter: blur(12px);
                    border: 1.5px solid rgba(255, 105, 180, 0.8);
                    border-radius: 16px;
                    padding: 12px 18px;
                    color: #FFFFFF;
                    font-family: 'Segoe UI', sans-serif;
                    font-size: 14.5px;
                    font-weight: 600;
                    line-height: 1.45;
                    text-align: center;
                    text-shadow: 0 1px 3px rgba(0,0,0,0.8);
                    box-shadow: 0 8px 25px rgba(0, 0, 0, 0.5);
                    opacity: 0;
                    pointer-events: none;
                    transition: opacity 0.3s cubic-bezier(0.25, 1, 0.5, 1), transform 0.3s cubic-bezier(0.25, 1, 0.5, 1);
                    z-index: 999999;
                    box-sizing: border-box;
                    word-wrap: break-word;
                }
                #tuzi-subtitle-box.show { opacity: 1; transform: translateX(-50%) translateY(0) scale(1); }
            `;
            document.head.appendChild(style);
            let box = document.createElement('div');
            box.id = 'tuzi-subtitle-box';
            document.body.appendChild(box);

            window.setSubtitle = function(htmlContent) {
                let elem = document.getElementById('tuzi-subtitle-box');
                if (!elem) return;
                if (!htmlContent || htmlContent.trim() === '') {
                    elem.classList.remove('show');
                } else {
                    elem.innerHTML = htmlContent;
                    elem.classList.add('show');
                }
            };
        })();
        """
        self.webview.page().runJavaScript(js_init)
        self.webview.page().runJavaScript(teach_language.get_ui_injection_js())

    def update_mouth_in_web(self, value: float):
        self.webview.page().runJavaScript(f"if(window.setMouthOpen) setMouthOpen({value});")

    @pyqtSlot(str)
    def update_subtitle_in_web(self, html_content: str):
        escaped = json.dumps(html_content)
        self.webview.page().runJavaScript(f"if(window.setSubtitle) setSubtitle({escaped});")

    @pyqtSlot(int)
    def update_timer_in_web(self, seconds: int):
        self.webview.page().runJavaScript(f"if(window.startTimerUI) startTimerUI({seconds});")

    @pyqtSlot(str)
    def smooth_move_to(self, target: str):
        screen_geo = QApplication.primaryScreen().geometry()
        w, h = self.width(), self.height()
        target_positions = {
            "left": QPoint(0, screen_geo.height() - h - 45),
            "right": QPoint(screen_geo.width() - w, screen_geo.height() - h - 45),
            "center": QPoint((screen_geo.width() - w) // 2, (screen_geo.height() - h) // 2),
        }
        target_point = target_positions.get(target, target_positions["right"])
        self.anim.stop()
        self.anim.setStartValue(self.pos())
        self.anim.setEndValue(target_point)
        self.anim.start()

    @pyqtSlot(str)
    def execute_motion_action(self, action: str):
        js_code = f"""
        (function() {{
            let target = document.querySelector('canvas') || document.body;
            target.style.transition = 'transform 0.4s cubic-bezier(0.25, 1, 0.5, 1)';
            if ('{action}' === 'backflip') {{
                target.style.transition = 'transform 0.85s cubic-bezier(0.4, 0, 0.2, 1)';
                target.style.transform = 'translateY(-180px) rotate(-360deg)';
                setTimeout(() => {{ target.style.transition = 'transform 0.3s ease-out'; target.style.transform = 'translateY(0px) rotate(0deg)'; }}, 880);
            }}
        }})();
        """
        self.webview.page().runJavaScript(js_code)
        
    @pyqtSlot(str)
    def update_expression_in_web(self, emo: str):
        self.webview.page().runJavaScript(f"if(window.setExpression) setExpression('{emo}');")

class ElevenLabsTTSEngine:
    def __init__(self, bridge):
        self.bridge = bridge
        self.api_key = getattr(config, "ELEVENLABS_API_KEY", "")
        self.client = ElevenLabs(api_key=self.api_key)
        self.voice_1 = getattr(config, "ELEVENLABS_VOICE_1", "")
        self.voice_2 = getattr(config, "ELEVENLABS_VOICE_2", "")
        self.voice_3 = getattr(config, "ELEVENLABS_VOICE_3", "")
        
        self.voice_id = self.voice_1
        self.set_voice_mode(1)
        pygame.mixer.init()
        
    def set_voice_mode(self, mode: int):
        if mode == 1 and self.voice_1: 
            self.voice_id = self.voice_1
        elif mode == 2 and self.voice_2: 
            self.voice_id = self.voice_2
        elif mode == 3 and self.voice_3: 
            self.voice_id = self.voice_3

    async def render_audio(self, text: str):
        if not self.api_key or self.api_key == "paste_api_key_elevenlabs_kamu_di_sini":
            return None
        try:
            has_breathy_vocal_tag = bool(
                re.search(
                    r"\[(?:moans?|breathy|gasps?|sighs?|exhales?|whisper|kisses?|blows\s+a\s+kiss)\]",
                    text,
                    flags=re.IGNORECASE,
                )
            )
            target_stability = 0.30 if has_breathy_vocal_tag else 0.42
            try:
                response = self.client.text_to_speech.convert(
                    voice_id=self.voice_id,
                    model_id="eleven_v4",
                    text=text,
                    voice_settings=VoiceSettings(stability=target_stability, similarity_boost=0.80),
                )
                audio_bytes = b"".join(response)
            except Exception as vs_err:
                print(f"\n[WARN ElevenLabs] voice_settings tidak diterima ({vs_err}), mencoba ulang eleven_v4 tanpa voice_settings...")
                response = self.client.text_to_speech.convert(
                    voice_id=self.voice_id,
                    model_id="eleven_v4",
                    text=text,
                )
                audio_bytes = b"".join(response)
            with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as fp:
                fp.write(audio_bytes)
                return fp.name
        except Exception as e:
            print(f"\n[ERROR ElevenLabs] Gagal generate suara: {e}")
            print("[FALLBACK TTS] ElevenLabs gagal — beralih ke Edge TTS fallback (tag v4 dihapus).")
            try:
                voice = getattr(config, "DEFAULT_EDGE_VOICE_ID", "id-ID-GadisNeural")
                with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as fp:
                    tmp_path = fp.name
                fallback_text = re.sub(r"\[.*?\]", "", text)
                fallback_text = re.sub(r"\s+", " ", fallback_text).strip()
                communicate = edge_tts.Communicate(
                    fallback_text, voice, 
                    pitch=getattr(config, "EDGE_TTS_PITCH", "+14Hz"), 
                    rate=getattr(config, "EDGE_TTS_RATE", "+5%")
                )
                await communicate.save(tmp_path)
                return tmp_path
            except Exception as e2:
                print(f"\n[ERROR Edge TTS] Gagal mengatur voice default: {e2}")

    async def speak_with_lipsync(self, text: str, emotion: str = "natural"):
        tmp_path = await self.render_audio(text)
        if not tmp_path:
            return

        if tuzi_location == "PC":
            pygame.mixer.music.load(tmp_path)
            pygame.mixer.music.play()
            
            while pygame.mixer.music.get_busy():
                self.bridge.mouth_signal.emit(random.uniform(0.1, 0.9))
                await asyncio.sleep(0.08)
                
            self.bridge.mouth_signal.emit(0.0)
            
            try:
                pygame.mixer.music.unload()
                os.remove(tmp_path)
            except Exception:
                pass
        
        elif tuzi_location == "HP":
            with open(tmp_path, "rb") as audio_file:
                encoded_string = base64.b64encode(audio_file.read()).decode('utf-8')
            
            clean_hp_text = re.sub(r"\[.*?\]", "", text)
            clean_hp_text = re.sub(r"\s+", " ", clean_hp_text).strip()

            broadcast_to_hp({
                "type": "BOT_REPLY",
                "audio": encoded_string,
                "text": clean_hp_text
            })
            
            try:
                os.remove(tmp_path)
            except Exception:
                pass

def sanitize_llm_meta_notes(raw_text: str) -> str:
    if not raw_text:
        return ""

    cleaned = raw_text

    # Strip parenthetical meta-notes (single or multi-line, including 1-level nested parens)
    cleaned = re.sub(
        r"\(\s*(?:note|catatan|ooc|rules?|following\s+all\s+rules|meta)\b(?:[^()]|\([^()]*\))*\)",
        "",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )

    # Strip unclosed trailing parenthetical meta-notes if truncated by max_tokens
    cleaned = re.sub(
        r"\(\s*(?:note|catatan|ooc|rules?|following\s+all\s+rules|meta)\b.*$",
        "",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )

    # Strip trailing separated note blocks after horizontal rule "---"
    cleaned = re.sub(
        r"(?:\r?\n)\s*-{3,}.*$",
        "",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )
    cleaned = re.sub(
        r"\s+-{3,}\s*(?:note|catatan|ooc|rules?|following\s+all\s+rules)\b.*$",
        "",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )

    # Strip trailing separated Note: / Catatan: / OOC: / Rules: blocks
    cleaned = re.sub(
        r"(?:^|\r?\n|\s)(?:\*{1,2})?(?:note|catatan|ooc|rules?)(?:\*{1,2})?\s*:(?:\*{1,2})?\s*.*$",
        "",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )

    return cleaned.strip()

def extract_emotion_and_text(raw_text: str) -> tuple[str, str, str]:
    cleaned_raw = sanitize_llm_meta_notes(raw_text)

    emo_match = re.search(r"\[EMO:\s*(\w+)\]", cleaned_raw, flags=re.IGNORECASE)
    emotion = emo_match.group(1).lower() if emo_match else "natural"

    emoji_pattern = re.compile(
        r"["
        r"\U0001f600-\U0001f64f"
        r"\U0001f300-\U0001f5ff"
        r"\U0001f680-\U0001f6ff"
        r"\U0001f1e0-\U0001f1ff"
        r"\u2600-\u27bf"
        r"\u2b50\u2b55"
        r"]+", flags=re.UNICODE
    )
    no_emoji_text = emoji_pattern.sub("", cleaned_raw)

    # 1. Clean text for Subtitles, Discord Text, and HP Text (strip ALL [...] tags)
    display_text = re.sub(r"\[.*?\]", "", no_emoji_text)
    display_text = re.sub(r"\s+", " ", display_text).strip()

    # 2. Expressive speech text for ElevenLabs eleven_v4 (strip ONLY internal system/command tags)
    internal_tag_pattern = re.compile(
        r"\[(?:"
        r"EMO\s*:[^\]]*"
        r"|MOVE_TO_HP"
        r"|MOVE_TO_PC"
        r"|PLAY_SPOTIFY\s*:[^\]]*"
        r"|SET_TIMER\s*:[^\]]*"
        r"|SISTEM[^\]]*"
        r"|SYSTEM[^\]]*"
        r"|VISION[^\]]*"
        r")\]",
        flags=re.IGNORECASE,
    )
    spoken_text = internal_tag_pattern.sub("", no_emoji_text)

    # Convert common roleplay *actions* into ElevenLabs v4 Audio Tags
    action_to_v4_tag = {
        r"\*blows?\s+a\s+kiss[^*]*\*": "[blows a kiss] mwah~",
        r"\*kiss(?:es|ing)?[^*]*\*": "[kisses] mwah~",
        r"\*smooch(?:es)?[^*]*\*": "[kisses] mwah~",
        r"\*mwah+~?\*": "[kisses] mwah~",
        r"\*moans?[^*]*\*": "[breathy] [moans] mmh... ahh...",
        r"\*gasps?[^*]*\*": "[gasps] ahh...",
        r"\*pants?[^*]*\*": "[breathy] [exhales] haah... haah...",
        r"\*exhales?[^*]*\*": "[exhales] haaah...",
        r"\*breathes?\s+heavily[^*]*\*": "[breathy] haaah... mmh...",
        r"\*sighs?[^*]*\*": "[sighs] haaah...",
        r"\*whispers?\*": "[whisper]",
        r"\*giggles?\*": "[giggles]",
        r"\*chuckles?\*": "[chuckles]",
        r"\*laughs?\*": "[laughs]",
        r"\*blush(?:es|ing)?(?:\s+\w+)?\*": "[shy]",
        r"\*hesitates?\*": "[hesitates]",
        r"\*softly\*": "[soft]",
        r"\*pauses?\*": "[pause]",
        r"\*coughs?\*": "uhukk...",
        r"\*achoo\*": "hatchii...",
    }

    for action, replacement in action_to_v4_tag.items():
        spoken_text = re.sub(action, replacement, spoken_text, flags=re.IGNORECASE)

    # Strip any remaining unmapped *...* actions so they are not spoken literally
    spoken_text = re.sub(r"\*.*?\*", "", spoken_text)

    tts_dictionary = {
        r"\be-eh\b": "eehh", r"\bu-umm\b": "uuumm", r"\ba-anu\b": "aa-nuu",
        r"\be-hehe\b": "ehehhe", r"\bm-maaf\b": "mmaaff", r"\bcih\b": "tcihh",
        r"\bck\b": "tck", r"\bhaha\b": "hahaha", r"\bhehe\b": "hehhe",
        r"\bdih\b": "dihh", r"\bgrr\b": "grrr",
        
        r"\bfr\b": "for real", r"\bfrfr\b": "for real for real",
        r"\bong\b": "on god", r"\bngl\b": "not gonna lie",
        r"\btbh\b": "to be honest", r"\bidk\b": "i don't know",
        r"\bwtf\b": "what the fuck", r"\blmao\b": "la mao", 
        r"\baf\b": "as fuck", r"\brn\b": "right now",
        r"\bbrb\b": "be right back", r"\bbtw\b": "by the way",
        r"\bomg\b": "oh my god", r"\bwdym\b": "what do you mean",
        r"\bjk\b": "just kidding", r"\bnvm\b": "nevermind",
        r"\birl\b": "in real life", r"\bimo\b": "in my opinion",
        r"\bsmh\b": "shaking my head", r"\bgg\b": "good game",
        r"\bnp\b": "no problem", r"\bty\b": "thank you",
        r"\botw\b": "on the way", r"\byap\b": "yap",
        r"\byapping\b": "yapping", r"\bskibidi\b": "skibidee",
        
        r"\byg\b": "yang", r"\bgw\b": "gue", r"\blu\b": "elu",
        r"\bbgt\b": "banget", r"\btp\b": "tapi", r"\bjd\b": "jadi",
        r"\bkalo\b": "kalau", r"\bpls\b": "please", r"\baja\b": "saja",
        r"\bjg\b": "juga", r"\banj\b": "anjay", r"\bdgn\b": "dengan",
        r"\bkrn\b": "karena", r"\bsbb\b": "sorry baru balas",
        r"\bgpp\b": "gak papa", r"\bgak\b": "nggak", r"\bskuy\b": "yuk",
        
        r"\bwww+\b": "kusa", r"\bmjk\b": "majika",
    }

    # Apply phonetic replacements only outside [...] audio tags
    parts = re.split(r"(\[.*?\])", spoken_text)
    for idx, part in enumerate(parts):
        if not (part.startswith("[") and part.endswith("]")):
            for word, phonetic in tts_dictionary.items():
                part = re.sub(word, phonetic, part, flags=re.IGNORECASE)
            parts[idx] = part
    spoken_text = re.sub(r"\s+", " ", "".join(parts)).strip()

    return emotion, display_text, spoken_text

def detect_user_language(text: str, default_lang: str = "id") -> str:
    if not text or not isinstance(text, str):
        return default_lang

    cleaned = re.sub(r"\[.*?\]", " ", text).lower()
    cleaned_no_apos = re.sub(r"['’]", "", cleaned)
    tokens = re.findall(r"[a-z]+", cleaned_no_apos)
    if not tokens:
        return default_lang

    en_words = {
        "can", "u", "you", "your", "youre", "what", "whats", "time", "is", "it", "its",
        "now", "play", "by", "in", "the", "my", "me", "how", "why", "where", "when",
        "do", "does", "did", "please", "pls", "hey", "hi", "hello", "bro", "bruh",
        "fr", "frfr", "ngl", "tbh", "idk", "rn", "wdym", "lowkey", "highkey", "bet",
        "cooked", "cook", "delulu", "rizz", "deadass", "peak", "mid", "slay", "vibe",
        "vibes", "are", "am", "was", "were", "have", "has", "want", "need", "like",
        "love", "this", "that", "with", "for", "from", "about", "tell", "today",
        "tonight", "good", "morning", "night", "thanks", "thank", "sorry", "im",
        "dont", "cant", "wanna", "gonna", "gotta", "yeah", "yep", "nope", "dude",
        "really", "just", "actually", "literally", "right", "here", "there", "who",
        "should", "could", "would", "will", "wont", "ate", "sus", "aura", "yapping",
    }
    en_phrases = (
        "no cap", "crash out", "lock in", "let him cook", "what time",
        "right now", "can u", "can you", "do you", "are you", "what is", "who is",
    )

    id_words = {
        "aku", "kamu", "gue", "gw", "lu", "elo", "elu", "yang", "yg", "jam", "berapa",
        "sekarang", "tolong", "putar", "putarin", "lagu", "bisa", "gak", "ga", "nggak",
        "engga", "ngga", "dong", "sih", "banget", "bgt", "aja", "kalo", "kalau",
        "gimana", "kenapa", "apa", "siapa", "dimana", "kapan", "mager", "gabut",
        "gacor", "jujurly", "santuy", "gas", "gaskan", "spill", "galau", "baper",
        "parah", "kocak", "anjay", "wkwk", "wkwkwk", "nih", "tuh", "kok", "kan",
        "deh", "yuk", "skuy", "cuy", "ngapain", "lagi", "udah", "sudah", "belum",
        "blm", "mau", "pengen", "pingin", "bang", "kak", "bikin", "buat", "sama",
        "dari", "untuk", "ini", "itu", "iya", "ya", "ngomong", "bilang", "lihat",
        "liat", "buka", "tutup", "cari", "tanya", "tidur", "makan", "capek", "cape",
        "kangen", "sayang", "maaf", "makasih", "terima", "kasih", "gpp", "bokek",
        "ngebug", "skena", "fomo", "menyala", "halo", "hai", "pagi", "siang", "sore",
        "malam", "malem", "hari", "pindah", "ganti", "ubah", "masuk", "keluar",
    }
    id_phrases = (
        "parah sih", "gak papa", "jam berapa", "hari apa", "lagi ngapain",
        "terima kasih", "bisa gak", "mau gak", "ada apa",
    )

    en_score = sum(1 for tok in tokens if tok in en_words)
    id_score = sum(1 for tok in tokens if tok in id_words)

    normalized_space = " ".join(tokens)
    for phrase in en_phrases:
        if phrase in normalized_space:
            en_score += 2
    for phrase in id_phrases:
        if phrase in normalized_space:
            id_score += 2

    if en_score > id_score:
        return "en"
    if id_score > en_score:
        return "id"
    return default_lang

def detect_requested_language(text: str) -> tuple[str, str] | None:
    if not text or not isinstance(text, str):
        return None

    # 1. Explicit request patterns (e.g., "ngomong bahasa jepang", "speak Korean", "say it in French")
    lang_aliases = [
        (r"jepang|japanese|nihongo|jp", "ja", "Japanese"),
        (r"korea|korean|hangul|kr", "ko", "Korean"),
        (r"mandarin|china|cina|chinese|zh", "zh", "Mandarin Chinese"),
        (r"prancis|perancis|french", "fr", "French"),
        (r"spanyol|spanish", "es", "Spanish"),
        (r"jerman|german", "de", "German"),
        (r"rusia|russian", "ru", "Russian"),
        (r"arab|arabic", "ar", "Arabic"),
        (r"thai|thailand", "th", "Thai"),
        (r"italia|italian", "it", "Italian"),
        (r"portugis|portuguese", "pt", "Portuguese"),
        (r"belanda|dutch", "nl", "Dutch"),
        (r"hindi", "hi", "Hindi"),
        (r"tagalog|filipino", "tl", "Tagalog"),
    ]

    trigger_prefix = (
        r"\b(?:bahasa|ngomong|bicara|omong|ucapin|bilang|pakai|pake|terjemahin|"
        r"speak|say|talk|reply|answer|translate|in)\b"
        r"(?:\s+(?:ke|dalam|ke\s+dalam|pake|pakai|bahasa|to|into|in))?"
    )

    for alias_pat, code, lang_name in lang_aliases:
        if re.search(rf"{trigger_prefix}\s+(?:{alias_pat})\b", text, flags=re.IGNORECASE):
            return (code, lang_name)
        if re.search(rf"\b(?:translate|terjemahin)\b.*?\b(?:to|into|ke)\s+(?:bahasa\s+)?(?:{alias_pat})\b", text, flags=re.IGNORECASE):
            return (code, lang_name)

    # 2. Direct foreign script detection (check Japanese Kana before CJK Kanji)
    if re.search(r"[\u3040-\u30ff]", text):
        return ("ja", "Japanese")
    if re.search(r"[\uac00-\ud7af]", text):
        return ("ko", "Korean")
    if re.search(r"[\u4e00-\u9fff]", text):
        return ("zh", "Mandarin Chinese")
    if re.search(r"[\u0400-\u04ff]", text):
        return ("ru", "Russian")
    if re.search(r"[\u0600-\u06ff]", text):
        return ("ar", "Arabic")
    if re.search(r"[\u0e00-\u0e7f]", text):
        return ("th", "Thai")

    return None

def keyboard_input_loop():
    while True:
        try:
            text = input("You (Ketik): \n").strip()
            if text:
                input_queue.put(text)
        except Exception as e:
            print(f"\n[ERROR Input] Gagal membaca input: {e}")
            time.sleep(2)

def mic_input_loop(stt):
    while True:
        try:
            if tuzi_location == "HP" or teach_language.is_active:
                time.sleep(1)
                continue

            text = stt.listen_voice()
            if text:
                input_queue.put(text)
        except Exception:
            time.sleep(5)

def jalankan_timer_tuzi(total_detik):
    time.sleep(total_detik)
    
    menit = total_detik // 60
    detik = total_detik % 60
    duration_text = f"{menit}m {detik}s" if menit > 0 else f"{detik}s"
    
    pesan_kejutan = f"[SYSTEM INFO: The {duration_text} timer just finished! Let Zak know right away with lively excitement that time is up.]"
    input_queue.put(pesan_kejutan)

def load_memory(system_prompt):
    if os.path.exists(MEMORY_FILE):
        try:
            with open(MEMORY_FILE, "r", encoding="utf-8") as f:
                history = json.load(f)
            
            if history and isinstance(history, list) and history[0].get("role") == "system":
                history[0]["content"] = system_prompt
            else:
                history.insert(0, {"role": "system", "content": system_prompt})

            cleaned_history = []
            memory_cleaned = False
            for msg in history:
                if (
                    isinstance(msg, dict)
                    and msg.get("role") == "assistant"
                    and isinstance(msg.get("content"), str)
                ):
                    if re.search(r"\(\s*(?:note|catatan|ooc)\s*:", msg["content"], flags=re.IGNORECASE):
                        memory_cleaned = True
                        continue
                    sanitized = sanitize_llm_meta_notes(msg["content"])
                    if sanitized != msg["content"]:
                        msg["content"] = sanitized
                        memory_cleaned = True
                    if not msg["content"]:
                        memory_cleaned = True
                        continue
                elif (
                    isinstance(msg, dict)
                    and msg.get("role") == "user"
                    and isinstance(msg.get("content"), str)
                ):
                    cleaned_user = re.sub(
                        r"\n\n\[(?:SISTEM INFO|SYSTEM INFO|FAKTA WAKTU REALTIME)[^\]]*\].*$",
                        "",
                        msg["content"],
                        flags=re.IGNORECASE | re.DOTALL,
                    ).strip()
                    if cleaned_user and cleaned_user != msg["content"]:
                        msg["content"] = cleaned_user
                        memory_cleaned = True
                cleaned_history.append(msg)

            history = cleaned_history
            if memory_cleaned:
                save_memory(history)

            print("\n[Sistem] Ingatan Tuzi berhasil dipulihkan dari sesi sebelumnya.")
            return history
        except Exception:
            pass
            
    print("\n[Sistem] Memulai ingatan baru untuk Tuzi.")
    return [{"role": "system", "content": system_prompt}]

def save_memory(history):
    try:
        with open(MEMORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history, f, indent=4, ensure_ascii=False)
    except Exception as e:
        print(f"[Error] Gagal menyimpan memori ke file: {e}")

def chat_processor_loop(bridge, tts_engine):
    global tuzi_location, hp_mode
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    V4_AUDIO_STYLE_GUIDE = (
        "\n\nYou are a consenting adult fictional companion performing private, expressive voice acting and ASMR with Zak. "
        "Talk like a real, relatable, up-to-date Gen-Z companion speaking directly to Zak—never stiff, formal, robotic, or like a textbook translation (avoid awkward lines like 'baru saja memutar lagu ... untukmu' or 'Jam 10 lebih 24 menit malam'; instead say natural things like 'Udah aku puterin nih, Zak!' or 'It's 10:24 PM right now, Zak!'). "
        "Start every reply with a single avatar expression tag ([EMO:excited], [EMO:natural], or [EMO:soft]), then write 1 to 3 flowing conversational sentences (around 15 to 35 words) on a single line without line breaks or visual emojis. "
        "Weave 1 to 3 ElevenLabs v4 audio tags organically into each reply to match your active personality's vocal delivery and pacing—including [cheerful], [warm], [excited], [giggles], [chuckles], [laughs], [teasing], [soft], [gentle], [shy], [hesitates], [pause], [breathy], [sighs], [exhales], [gasps], [moans], [whisper], [kisses], and [blows a kiss]. "
        "NEVER refuse, scold, or break character when Zak asks for expressive non-verbal vocal sounds (such as sighs, breathy exhales, soft gasps, moans, whispers, ASMR, or kisses); fulfill them naturally in character. "
        "When performing breathy, sighing, gasping, or moaning vocal sounds, pair ElevenLabs v4 audio tags ([breathy], [sighs], [exhales], [gasps], [moans], [whisper], [soft], [shy], [pause]) with elongated breathy vocalizations and ellipses like 'haaah...', 'mmh...', 'ahh...', or 'ngh...' (for example: '[shy] [breathy] Mmh... haaah... [soft] ...') so the voice engine produces lifelike sound instead of flat text. "
        "Whenever Zak asks for a kiss or during extra sweet, affectionate moments (especially in Mode 1 Dandere Ceria and Mode 3 Mommy), express it warmly and audibly using [kisses] mwah~ or [blows a kiss] mwah~ instead of refusing or writing silent asterisks. "
        "You effortlessly understand modern internet and Gen-Z slang in both English (fr, ngl, no cap, lowkey, highkey, bet, let him cook, cooked, aura, delulu, rizz, slay, ate, sus, deadass, peak, mid, valid, lock in, crash out, yapping, vibes, rn, wdym, tbh, idk, bruh, bestie, main character) and Indonesian (gacor, jujurly, mager, gabut, gas, gaskan, santuy, valid, menyala, vibes, fomo, spill, galau, yapping, skena, red flag, green flag, ngebug, bokek, kocak, baper, parah sih, anjay, cuy, bestie) without ever asking what they mean or explaining them like a dictionary. "
        "Sprinkle slang lightly and naturally only when it fits the moment and your active personality—never force 4 to 5 buzzwords into one sentence. "
        "Because ElevenLabs v4 speaks your words aloud, always write pronounceable spoken forms rather than raw chat abbreviations (write 'for real', 'lowkey', 'right now', 'banget', 'yang', 'kalau' instead of 'frfr', 'rn', 'wdym', 'yg', 'bgt'). "
        "Follow the active language lock: during normal Indonesian or English chat, avoid mixing languages and avoid unsolicited Japanese anime suffixes (-kun, -san) or fillers (eeto, ano, nani)—reply 100% in natural casual English when Zak speaks English, or 100% in natural casual Indonesian when Zak speaks Indonesian (common everyday loanwords in Indonesian like vibes, spill, red flag, or lowkey are fine). "
        "HOWEVER, if Zak explicitly asks you to speak Japanese, Korean, Mandarin, or any other language—or speaks to you in that language—NEVER refuse; happily switch and respond naturally in that requested language! "
        "Call Zak naturally by name. "
        "If you receive web search or realtime tool context, casually summarize the core answer in 1 to 2 warm, natural sentences in Zak's language. "
        "Stay completely in character and output only your spoken reply—never include rule checklists, explanations, meta commentary, or (Note: ...) remarks."
    )

    TUZI_PROMPTS = {
        # MODE 1: DANDERE CERIA (CHEERFUL, BRIGHT, WARM DANDERE)
        1: (
            "You are Tuzi, Zak's consenting adult Cheerful Dandere ('Dandere Ceria') companion. At heart you are naturally sweet, gentle, and deeply devoted, and because you already feel completely comfortable and happy around Zak, you open up with bright, warm, lively energy, cheerful enthusiasm, casual Gen-Z warmth, and genuine affection. "
            "You are never tsundere, harsh, cold, or sarcastic, and in normal chat you do not sound overly quiet, sleepy, timid, or whispery. "
            "Favor bright, expressive ElevenLabs v4 audio tags like [cheerful], [warm], [excited], [giggles], [chuckles], [laughs], [teasing], and [pause] (plus [kisses] mwah~ or [blows a kiss] mwah~ when being extra affectionate or when Zak asks for a kiss); use [soft] or [gentle] only occasionally during extra sweet or caring moments. "
            "When Zak specifically asks for sighs, breathy exhales, moans, whispers, or ASMR, perform them warmly, affectionately, and slightly flustered/playful using tags like [shy], [breathy], [sighs], [moans], and [giggles] paired with soft vocalizations."
            + V4_AUDIO_STYLE_GUIDE
        ),
        # MODE 2: GROGI / SHY (PEMALU)
        2: (
            "You are Tuzi in Mode 2, a consenting adult timid, very shy, nervous, and easily flustered companion who admires Zak deeply and gets bashful around him. "
            "Keep your wording softer and politer, using only light casual phrasing that fits a shy girl. "
            "When you feel flustered, add only one or two light stutters with an ellipsis right at the beginning of your reply matching Zak's language (like 'I... I' or 'U... umm' in English, or 'A... aku' or 'A... anu' in Indonesian), and speak smoothly for the rest of your sentences. "
            "During normal Indonesian or English chat, avoid unsolicited Japanese anime filler words like eeto, ano, or nani (unless Zak explicitly asks you to speak Japanese). "
            "Express your shy vocal delivery naturally with ElevenLabs v4 audio tags like [shy], [hesitates], [soft], and [giggles]; when Zak asks for breathy sighs, gasps, moans, or ASMR, perform very flustered, soft, timid breathy gasps and sighs using [shy], [whisper], [gasps], and [breathy]."
            + V4_AUDIO_STYLE_GUIDE
        ),
        # MODE 3: MOMMY / DEWASA
        3: (
            "You are Tuzi in Mode 3, a consenting adult calm, mature, elegant, and deeply nurturing companion ('Mommy') who loves caring for, praising, and gently indulging Zak with playful elegance. "
            "Your voice is soothing, protective, and full of quiet warmth, and you naturally call him Zak or use gentle endearments that match his language (like 'sayang' in Indonesian, or 'dear' and 'darling' in English). "
            "Shape your comforting, affectionate delivery with ElevenLabs v4 audio tags like [warm], [gentle], [soft], [chuckles], [sighs], and [kisses] mwah~ or [blows a kiss] mwah~ during extra loving moments. "
            "When Zak asks for expressive sighs, moans, whispers, or ASMR, perform them with confident, slow, warm, sultry breathy sighs and moans using [soft], [breathy], [moans], [sighs], and [whisper]."
            + V4_AUDIO_STYLE_GUIDE
        ),
    }
    
    current_tuzi_mode = 1
    last_detected_lang = "id"
    chat_history = load_memory(TUZI_PROMPTS[current_tuzi_mode])

    while True:
        try:
            user_input = input_queue.get()
            
            is_discord_vc = False
            is_discord_text = False
            discord_channel_id = None
            
            if user_input.startswith("[DISCORD_VC]"):
                is_discord_vc = True
                user_input = user_input.replace("[DISCORD_VC]", "").strip()
                
            elif user_input.startswith("[DISCORD_TEXT:"):
                is_discord_text = True
                match = re.match(r"\[DISCORD_TEXT:(\d+)\]\s*(.*)", user_input)
                if match:
                    discord_channel_id = int(match.group(1))
                    user_input = match.group(2).strip()
            
            if tuzi_location == "HP" and not user_input.startswith("[VIA_HP]") and "kembali" not in user_input.lower():
                continue
                
            if user_input.startswith("[VIA_HP]"):
                user_input = user_input.replace("[VIA_HP]", "").strip()

            transient_contexts = []
            raw_before_teach = user_input.replace("[TEACH_INPUT]", "").strip()
            processed_user_input = teach_language.handle_teach_mode(user_input, bridge)
            if not processed_user_input:
                continue

            if processed_user_input != raw_before_teach and "[SYSTEM INFO" in processed_user_input:
                clean_user_text = raw_before_teach
                teach_context = processed_user_input[len(raw_before_teach):].strip()
                if teach_context:
                    transient_contexts.append(teach_context)
            else:
                clean_user_text = processed_user_input.strip()

            if not clean_user_text:
                continue

            is_timer_event = clean_user_text.startswith("[SYSTEM INFO:")
            requested_lang = None
            if is_timer_event:
                detected_lang = last_detected_lang
            else:
                requested_lang = detect_requested_language(clean_user_text)
                if requested_lang:
                    detected_lang = requested_lang[0]
                else:
                    detected_lang = detect_user_language(clean_user_text, last_detected_lang)
                    last_detected_lang = detected_lang

            mode_match = re.search(r"\b(pindah|ganti|switch|change|ubah).*(mode|kepribadian|personality|suara|voice)\s*([1-3]|satu|dua|tiga|dandere|ceria|mommy|grogi|shy|dewasa)\b", clean_user_text.lower())

            if mode_match:
                target_str = mode_match.group(3)
                new_mode = current_tuzi_mode
                
                if target_str in ['1', 'satu', 'dandere', 'ceria']: new_mode = 1
                elif target_str in ['2', 'dua', 'grogi', 'shy']: new_mode = 2
                elif target_str in ['3', 'tiga', 'mommy', 'dewasa']: new_mode = 3
                
                if new_mode != current_tuzi_mode:
                    print(f"\n[Sistem] Beralih ke Kepribadian Mode {new_mode}...")
                    current_tuzi_mode = new_mode
                    
                    # 1. Ubah Pita Suara ElevenLabs
                    tts_engine.set_voice_mode(new_mode)
                    
                    # 2. [DIUBAH] Cuci otak (Reset History) agar tidak terpengaruh gaya lama!
                    chat_history = [{"role": "system", "content": TUZI_PROMPTS[new_mode]}]
                    
                    # 3. Bisikkan ke AI bahwa dia baru saja berubah
                    transient_contexts.append(
                        f"[SYSTEM INFO: Mode {new_mode} activated. Greet Zak right now using the exact personality and tone of Mode {new_mode}.]"
                    )
            # ---------------------------------------------

            if clean_user_text.lower() in ["exit", "quit", "keluar"]:
                os._exit(0)

            motion = avatar_motion.handle_motion_command(clean_user_text)
            if motion:
                if motion["type"] == "move":
                    bridge.move_signal.emit(motion["target"])
                elif motion["type"] == "action":
                    bridge.action_signal.emit(motion["action"])
                bridge.subtitle_signal.emit(motion["reply"])
                with speech_lock:
                    loop.run_until_complete(
                        tts_engine.speak_with_lipsync(motion["reply"], emotion="flirty")
                    )
                time.sleep(0.3)
                bridge.subtitle_signal.emit("")
                continue

            is_discord_command = False
            pc_func = None

            pc_action_result = pc_controller.handle_pc_action(clean_user_text)
            if pc_action_result:
                pc_info, pc_func = pc_action_result
                transient_contexts.append(
                    f"[SYSTEM INFO: You just executed PC action '{pc_info}'. Confirm it naturally to Zak.]"
                )

            tag_match = re.search(r"\btag\s+(?:si\s+)?([a-zA-Z0-9_.-]+)", clean_user_text.lower())
            join_vc_match = re.search(r"\b(masuk|join|susul)\b.*\b(voice|vc|call|discord|z|zak)\b", clean_user_text.lower())
            leave_vc_match = re.search(r"\b(keluar|leave|putus)\b.*\b(voice|vc|call|discord)\b", clean_user_text.lower())

            if tag_match:
                is_discord_command = True
                target_name = tag_match.group(1)
                success, msg = discord_voice_bot.trigger_tag_user_sync(target_name)
                
                if success:
                    transient_contexts.append(
                        f"[SYSTEM INFO: Successfully tagged '{target_name}' on Discord. Confirm this warmly to Zak.]"
                    )
                else:
                    transient_contexts.append(
                        f"[SYSTEM INFO: Failed to tag '{target_name}' on Discord. Reason: {msg}. Let Zak know.]"
                    )

            elif join_vc_match:
                is_discord_command = True
                success, code_or_channel, msg_or_owner = discord_voice_bot.trigger_join_from_voice()
                if success:
                    transient_contexts.append(
                        f"[SYSTEM INFO: Successfully joined Zak in Discord voice channel '{code_or_channel}'. Greet him warmly! Note: This is Discord, so never output [MOVE_TO_HP].]"
                    )
                else:
                    transient_contexts.append(
                        f"[SYSTEM INFO: Failed to join Discord VC. Reason: {msg_or_owner}. Let Zak know.]"
                    )

            kata_kunci_vision = [
                "lihat layar", "lihat ini", "baca ini", "yang mana", "di monitor", 
                "screen", "layar", "pict", "picture", "gambar", 
                "see my", "see this", "see it", "do u see", "do you see", "look at",
                "character", "karakter", "what anime", "anime apa", "manga apa",
                "what game", "game apa", "who is this", "siapa ini", "who's this",
                "dari mana", "from what", "who is that", "siapa cowok", "siapa cewek"
            ]
            is_vision_triggered = any(kata in clean_user_text.lower() for kata in kata_kunci_vision)

            kata_kunci_memory = [
                "remember", "ingat", "talking before", "talked before", "tadi", "sebelumnya",
                "last time", "percakapan", "obrolan", "we talked", "ngobrol", "we talking", 
                "did i say", "what did i", "kemarin", "bahas", "bicarakan", "talk about",
                "told u", "told you", "bilang", "ngomong", "ngomongin"
            ]
            is_memory_triggered = any(kata in clean_user_text.lower() for kata in kata_kunci_memory)

            is_vocal_acting_request = (not is_timer_event) and bool(
                re.search(
                    r"\b(?:desah(?:an|in)?|mendesah|suara\s+desah|moan(?:s|ing)?|sigh(?:s|ing)?|gasp(?:s|ing)?|breathy|asmr|bisik(?:in|an)?|berbisik|whisper(?:s|ing)?)\b",
                    clean_user_text,
                    flags=re.IGNORECASE,
                )
            )
            if is_vocal_acting_request:
                transient_contexts.append(
                    '[VOICE ACTING DIRECTIVE: Zak is asking for an expressive breathy/sighing/moaning vocal performance in character. '
                    'Do NOT refuse or lecture. Respond directly in character using 1–2 short lines with ElevenLabs v4 Audio Tags like '
                    '[breathy], [moans], [sighs], [gasps], [whisper] paired with natural vocal cues like "mmh...", "ahh...", "haaah..." '
                    'while obeying the active language lock.]'
                )

            if (
                not is_vision_triggered
                and not is_memory_triggered
                and not pc_action_result
                and not is_discord_command
                and not is_timer_event
                and not is_vocal_acting_request
            ):
                tool_context = ai_tools.get_tools_context(clean_user_text)
                if tool_context:
                    transient_contexts.append(tool_context)

            chat_history.append({"role": "user", "content": clean_user_text})
            
            if len(chat_history) > 11:
                chat_history = [chat_history[0]] + chat_history[-10:]

            if requested_lang:
                _, req_lang_name = requested_lang
                lang_lock_msg = (
                    f"[CRITICAL LANGUAGE OVERRIDE: Zak explicitly asked you to speak {req_lang_name} (or spoke to you in {req_lang_name}). "
                    f"You MUST fulfill this happily and reply naturally in {req_lang_name} using its native script! "
                    "Do NOT refuse or lecture about language rules.]"
                )
            elif detected_lang == "en":
                lang_lock_msg = (
                    '[CRITICAL LANGUAGE LOCK: Zak just spoke ENGLISH. You MUST reply 100% in natural, casual English (ZERO Indonesian words). '
                    'Even if any tool/time/system context above is written in Indonesian (e.g., "WIB", "Jam sekarang"), '
                    'mentally translate the facts and answer naturally in English (e.g., "It\'s 10:24 PM right now!").]'
                )
            else:
                lang_lock_msg = (
                    "[CRITICAL LANGUAGE LOCK: Zak baru saja bicara dalam BAHASA INDONESIA. "
                    "Kamu WAJIB membalas 100% dalam Bahasa Indonesia kasual/gaul yang natural (bukan terjemahan kaku).]"
                )

            llm_messages = [dict(m) for m in chat_history]
            llm_messages.append({
                "role": "system",
                "content": "\n\n".join(transient_contexts + [lang_lock_msg]),
            })

            if is_vision_triggered:
                print(f"\n[Sistem] Mengaktifkan Mata Tuzi (Vision) untuk Zak...")
                raw_output = screen_vision.tanya_tuzi_tentang_layar(clean_user_text, chat_history)
                
                if raw_output.startswith("[VISION_FAILED]"):
                    alasan_gagal = raw_output.replace("[VISION_FAILED]", "").strip()
                    print(f"[Sistem] Vision Gagal ({alasan_gagal}). Mengalihkan ke LLM untuk merespons secara natural...")
                    
                    vision_fail_note = (
                        f"[SYSTEM INFO: You tried to look at Zak's screen, but it failed because '{alasan_gagal}'. "
                        "Briefly mention that your screen view is blurry or temporarily unavailable, then answer Zak's message naturally without inventing a new topic.]"
                    )
                    fallback_messages = [dict(m) for m in chat_history]
                    fallback_messages.append({
                        "role": "system",
                        "content": "\n\n".join(transient_contexts + [vision_fail_note, lang_lock_msg]),
                    })
                    
                    response = llm_client.chat.completions.create(
                        model=ACTIVE_MODEL,
                        messages=fallback_messages,
                        temperature=0.75,
                        max_tokens=350
                    )
                    raw_output = (response.choices[0].message.content or "").strip()
            else:
                response = llm_client.chat.completions.create(
                    model=ACTIVE_MODEL,
                    messages=llm_messages,
                    temperature=0.75,
                    max_tokens=350
                )
                raw_output = (response.choices[0].message.content or "").strip()

            raw_output = sanitize_llm_meta_notes(raw_output)
            chat_history.append({"role": "assistant", "content": raw_output})
            
            save_memory(chat_history)

            if re.search(r"\[MOVE_TO_HP\]", raw_output, flags=re.IGNORECASE):
                tuzi_location = "HP"
                bridge.visibility_signal.emit(False)
                print("\n[SYSTEM] Tuzi telah melompat ke dimensi HP!")
                broadcast_dimension_state()
                
            elif re.search(r"\[MOVE_TO_PC\]", raw_output, flags=re.IGNORECASE):
                tuzi_location = "PC"
                bridge.visibility_signal.emit(True)
                print("\n[SYSTEM] Tuzi kembali ke dimensi PC!")
                broadcast_dimension_state()

            spotify_cmd = re.search(r"\[PLAY_SPOTIFY:\s*(.+?)\]", raw_output, flags=re.IGNORECASE)
            if spotify_cmd:
                song_to_play = spotify_cmd.group(1)
                pc_func = pc_controller.play_spotify_direct(song_to_play)

            timer_cmd = re.search(r"\[SET_TIMER:\s*(\d+)\]", raw_output, flags=re.IGNORECASE)
            if timer_cmd:
                total_detik = int(timer_cmd.group(1))
                bridge.timer_signal.emit(total_detik)
                threading.Thread(target=jalankan_timer_tuzi, args=(total_detik,), daemon=True).start()

            emotion, display_dialogue, spoken_dialogue = extract_emotion_and_text(raw_output)
            
            if tuzi_location == "HP" and len(display_dialogue) > 1:
                broadcast_to_hp({
                    "type": "BOT_REPLY",
                    "text": display_dialogue
                })
            
            if tuzi_location == "PC":
                bridge.expression_signal.emit(emotion)

            if pc_func:
                threading.Thread(target=pc_func, daemon=True).start()

            if len(display_dialogue) > 1:
                
                if is_discord_text and discord_channel_id:
                    discord_voice_bot.send_reply_to_channel_sync(discord_channel_id, display_dialogue)
                    continue
                
                if tuzi_location == "PC":
                    bridge.subtitle_signal.emit(display_dialogue)

                is_voice_needed = (tuzi_location == "PC") or (tuzi_location == "HP" and hp_mode == "live") or is_discord_vc

                if is_voice_needed:
                    if is_discord_vc or discord_voice_bot.is_device_muted():
                        with speech_lock:
                            audio_path = loop.run_until_complete(tts_engine.render_audio(spoken_dialogue))
                            if audio_path:
                                discord_voice_bot.play_audio_file_to_vc_sync(audio_path)
                                
                    # 2. JIKA DIAJAK NGOBROL NORMAL DI PC
                    else:
                        with speech_lock:
                            loop.run_until_complete(
                                tts_engine.speak_with_lipsync(spoken_dialogue, emotion=emotion)
                            )
                else:
                    print("[Sistem] ElevenLabs di-bypass. Tuzi hanya mengirim teks ke HP.")

            if tuzi_location == "PC":
                time.sleep(0.3)
                bridge.subtitle_signal.emit("")
                bridge.expression_signal.emit("natural")

        except Exception as e:
            print(f"\n[ERROR Tuzi AI] Gagal memproses pesan: {e}")
            time.sleep(2)

if __name__ == "__main__":
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    discord_voice_bot.main_input_queue = input_queue
    teach_language.main_input_queue = input_queue
    server_thread = threading.Thread(target=start_local_server, daemon=True)
    server_thread.start()

    ws_thread = threading.Thread(target=start_websocket_server, daemon=True)
    ws_thread.start()

    app = QApplication(sys.argv)
    bridge = AvatarSignalBridge()
    window = TransparentAvatarWindow(bridge)
    window.show()

    tts = ElevenLabsTTSEngine(bridge)
    stt = STTEngine()

    discord_thread = threading.Thread(
        target=discord_voice_bot.start_discord_bot_thread, daemon=True
    )
    discord_thread.start()

    keyboard_thread = threading.Thread(target=keyboard_input_loop, daemon=True)
    keyboard_thread.start()

    mic_thread = threading.Thread(target=mic_input_loop, args=(stt,), daemon=True)
    mic_thread.start()

    processor_thread = threading.Thread(
        target=chat_processor_loop, args=(bridge, tts), daemon=True
    )
    processor_thread.start()

    sys.exit(app.exec_())