"""
GTI Links Monitor
Monitor de disponibilidade de links e APIs com alerta visual e sonoro.

Recursos principais:
  - Confirmação de falha (N tentativas) antes de disparar alarme, evitando alarme falso
  - Suporte a APIs autenticadas (headers customizados, corpo de requisição, SSL opcional)
  - Histórico de incidentes persistido em disco + uptime acumulado entre execuções
  - Alarme sonoro com cadeia de fallback e aviso quando o áudio não está disponível
  - Alerta na barra de tarefas mesmo com a janela minimizada
  - Reconhecimento de alarme (silencia o incidente atual, rearma em incidente novo)
"""

import csv
import ctypes
import io
import json
import math
import os
import queue
import shutil
import struct
import sys
import threading
import time
import tkinter as tk
import wave
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from tkinter import filedialog, messagebox, ttk

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

APP_NAME = "GTI Links Monitor"
APP_VERSION = "3.1.0"


def base_dir():
    """Pasta onde ficam config e histórico.

    Empacotado com PyInstaller --onefile, __file__ aponta para uma pasta temporária
    que o Windows apaga ao fechar o programa — gravar lá perderia os dados a cada
    execução. Congelado, usa a pasta do .exe.
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


BASE_DIR = base_dir()
CONFIG_FILE = os.path.join(BASE_DIR, "monitores.json")
HISTORY_FILE = os.path.join(BASE_DIR, "historico.jsonl")

IS_WIN = sys.platform == "win32"

# ---------------------------------------------------------------- tema
C_BG = "#0f1420"
C_PANEL = "#161d2e"
C_PANEL_2 = "#1d2639"
C_BORDER = "#2a3550"
C_TEXT = "#e6ebf5"
C_MUTED = "#8592ad"
C_ACCENT = "#3d7eff"
C_OK = "#22c55e"
C_FAIL = "#ef4444"
C_WARN = "#f59e0b"
C_IDLE = "#64748b"
C_ALARM_BG = "#7f1d1d"

STATUS_ONLINE = "ONLINE"
STATUS_SLOW = "LENTO"
STATUS_UNSTABLE = "INSTÁVEL"
STATUS_OFFLINE = "OFFLINE"
STATUS_CHECKING = "VERIFICANDO"
STATUS_PAUSED = "PAUSADO"
STATUS_UNKNOWN = "AGUARDANDO"

STATUS_COLOR = {
    STATUS_ONLINE: C_OK,
    STATUS_SLOW: C_WARN,
    STATUS_UNSTABLE: C_WARN,
    STATUS_OFFLINE: C_FAIL,
    STATUS_CHECKING: C_ACCENT,
    STATUS_PAUSED: C_IDLE,
    STATUS_UNKNOWN: C_IDLE,
}

# status que contam como "no ar" para o cálculo de uptime
HEALTHY = (STATUS_ONLINE, STATUS_SLOW)


# ---------------------------------------------------------------- áudio
def make_tone(freq, ms, vol=0.55, rate=22050):
    """Gera um WAV de onda senoidal em memória, com envelope para evitar estalos."""
    n = int(rate * ms / 1000)
    fade = max(1, int(rate * 0.005))
    frames = bytearray()
    for i in range(n):
        env = min(1.0, i / fade, (n - i) / fade)
        frames += struct.pack("<h", int(32767 * vol * env * math.sin(2 * math.pi * freq * i / rate)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return buf.getvalue()


def mci(cmd):
    """Envia um comando MCI ao Windows. Retorna (codigo_erro, resposta)."""
    buf = ctypes.create_unicode_buffer(255)
    err = ctypes.windll.winmm.mciSendStringW(cmd, buf, 254, None)
    return err, buf.value


SOUND_EXTS = (".wav", ".mp3", ".wma", ".mid", ".midi")


def sound_is_supported(path):
    return bool(path) and os.path.splitext(path)[1].lower() in SOUND_EXTS


class Alarm:
    """
    Alarme intermitente enquanto houver falha confirmada.

    Toca o arquivo definido em `sound_path` (WAV/MP3 via MCI do Windows). Sem arquivo
    — ou se ele falhar/sumir — cai no bipe sintetizado embutido, que por sua vez tenta
    WAV pela placa de som (funciona sob acesso remoto), winsound.Beep e MessageBeep.
    O alarme nunca fica mudo silenciosamente: `audio_ok`/`file_error` avisam a interface.
    """

    def __init__(self):
        self._on = threading.Event()
        self._stop = threading.Event()
        self.enabled = True
        self.audio_ok = None          # None = ainda não testado
        self.sound_path = ""          # "" = tom embutido
        self.file_error = None        # arquivo que falhou ao tocar
        self._method = None
        self._tones = {}
        self._alias = 0
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    # ---- reprodução de arquivo
    def play_file(self, path, interruptible=True):
        """Toca um arquivo de áudio. Retorna True se conseguiu. Não bloqueia o alarme
        até o fim: verifica a cada 100ms se deve parar (ack/mute/desligar)."""
        if not IS_WIN:
            return False
        if not path or not os.path.exists(path):
            return False
        self._alias += 1
        alias = f"gtisnd{self._alias}"
        err, _ = mci(f'open "{path}" type mpegvideo alias {alias}')
        if err:
            err, _ = mci(f'open "{path}" alias {alias}')   # deixa o Windows deduzir o tipo
        if err:
            return False
        try:
            err, _ = mci(f"play {alias} from 0")
            if err:
                return False
            while not self._stop.is_set():
                _, mode = mci(f"status {alias} mode")
                if "playing" not in mode:
                    break
                if interruptible and (not self._on.is_set() or not self.enabled):
                    mci(f"stop {alias}")
                    break
                time.sleep(0.1)
            return True
        finally:
            mci(f"close {alias}")

    def _tone(self, freq, ms, vol=0.55):
        key = (freq, ms, vol)
        if key not in self._tones:
            self._tones[key] = make_tone(freq, ms, vol=vol)
        return self._tones[key]

    def _play(self, freq, ms, vol=0.55):
        if IS_WIN:
            import winsound
            # 1) WAV em memória — passa pelo dispositivo de áudio padrão
            if self._method in (None, "wav"):
                try:
                    winsound.PlaySound(self._tone(freq, ms, vol), winsound.SND_MEMORY)
                    self._method = "wav"
                    return True
                except Exception:
                    if self._method == "wav":
                        self._method = None
            # 2) alto-falante do sistema
            if self._method in (None, "beep"):
                try:
                    winsound.Beep(freq, ms)
                    self._method = "beep"
                    return True
                except Exception:
                    if self._method == "beep":
                        self._method = None
            # 3) último recurso
            try:
                winsound.MessageBeep(winsound.MB_ICONHAND)
                self._method = "messagebeep"
                time.sleep(ms / 1000)
                return True
            except Exception:
                return False
        try:
            sys.stdout.write("\a")
            sys.stdout.flush()
            time.sleep(ms / 1000)
            return True
        except Exception:
            return False

    def chime(self, path=""):
        """Toque único de aviso (amarelo). Não interrompe nem compete com o alarme
        vermelho: roda em thread própria e toca uma vez só."""
        threading.Thread(target=self._chime_bg, args=(path,), daemon=True).start()

    def _chime_bg(self, path):
        if path and os.path.exists(path):
            if self.play_file(path, interruptible=False):
                return
            self.file_error = path      # cai no toque embutido, sem ficar mudo
        # toque embutido: dois tons curtos e suaves, bem menos agressivo que a sirene
        for freq in (784, 1047):
            if self._stop.is_set():
                return
            self._play(freq, 120, vol=0.28)

    def selftest(self):
        """Toca um tom curto e silencioso para descobrir se há áudio. Retorna bool."""
        ok = False
        try:
            if IS_WIN:
                import winsound
                try:
                    winsound.PlaySound(make_tone(880, 60, vol=0.01), winsound.SND_MEMORY)
                    self._method = "wav"
                    ok = True
                except Exception:
                    try:
                        winsound.MessageBeep(winsound.MB_OK)
                        self._method = "messagebeep"
                        ok = True
                    except Exception:
                        ok = False
            else:
                ok = True
        except Exception:
            ok = False
        self.audio_ok = ok
        return ok

    def _loop(self):
        while not self._stop.is_set():
            if not self._on.wait(timeout=0.2):
                continue
            if not self.enabled:
                time.sleep(0.3)
                continue

            path = self.sound_path
            if path:
                if self.play_file(path):
                    self.file_error = None
                    self.audio_ok = True
                    time.sleep(0.2)
                    continue
                # arquivo sumiu ou não pôde ser tocado -> não fica mudo, usa o bipe
                self.file_error = path

            played = self._play(880, 220)
            if self._on.is_set() and self.enabled:
                self._play(660, 220)
            if played is False:
                self.audio_ok = False
            time.sleep(0.3)

    def start(self):
        self._on.set()

    def stop(self):
        self._on.clear()

    def shutdown(self):
        self._on.clear()
        self._stop.set()


# ---------------------------------------------------------------- iniciar com o Windows
# HKCU (usuário atual), não HKLM: não exige administrador e vale só para quem configurou.
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def startup_command():
    """Comando que o Windows vai executar no logon."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    # rodando pelo código-fonte: pythonw evita a janela preta de console
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    exe = pyw if os.path.exists(pyw) else sys.executable
    return f'"{exe}" "{os.path.abspath(__file__)}"'


def startup_get(nome=APP_NAME):
    """Comando registrado hoje, ou None. O registro é a fonte da verdade — não o
    arquivo de configuração, que pode estar dessincronizado."""
    if not IS_WIN:
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            valor, _ = winreg.QueryValueEx(k, nome)
            return valor
    except (FileNotFoundError, OSError):
        return None


def startup_set(ligar, nome=APP_NAME):
    """Liga/desliga o início automático. Retorna (ok, mensagem_de_erro)."""
    if not IS_WIN:
        return False, "Disponível apenas no Windows."
    try:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as k:
            if ligar:
                winreg.SetValueEx(k, nome, 0, winreg.REG_SZ, startup_command())
            else:
                try:
                    winreg.DeleteValue(k, nome)
                except FileNotFoundError:
                    pass       # já estava desligado
        return True, ""
    except PermissionError:
        return False, ("Sem permissão para gravar no registro do Windows.\n"
                       "A política da máquina pode estar bloqueando.")
    except OSError as e:
        return False, f"Erro do registro do Windows:\n{e}"


def startup_sync():
    """Se o programa foi movido de pasta, corrige o caminho registrado.

    Sem isto, mover o .exe deixa uma entrada apontando para o nada: o Windows
    tentaria abrir um arquivo inexistente a cada logon, em silêncio.
    """
    atual = startup_get()
    if atual and atual != startup_command():
        startup_set(True)
        return True
    return False


def flash_taskbar(root):
    """Pisca o botão da janela na barra de tarefas (Windows), útil se estiver minimizada."""
    if not IS_WIN:
        return
    try:
        class FLASHWINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("hwnd", ctypes.c_void_p),
                        ("dwFlags", ctypes.c_uint), ("uCount", ctypes.c_uint),
                        ("dwTimeout", ctypes.c_uint)]
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        FLASHW_ALL, FLASHW_TIMERNOFG = 0x3, 0xC
        fi = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, FLASHW_ALL | FLASHW_TIMERNOFG, 0, 0)
        ctypes.windll.user32.FlashWindowEx(ctypes.byref(fi))
    except Exception:
        pass


# ---------------------------------------------------------------- modelo
PERSIST = ("name", "url", "kind", "method", "expected_status", "expect_text",
           "interval", "timeout", "enabled", "headers_raw", "body", "verify_ssl",
           "fail_threshold", "retry_delay", "slow_ms", "sound", "checks", "oks")


@dataclass(eq=False)  # eq=False -> comparação por identidade; evita apagar o monitor errado
class Target:
    name: str
    url: str
    kind: str = "Link"
    method: str = "GET"
    expected_status: int = 200
    expect_text: str = ""
    interval: int = 30
    timeout: int = 10
    enabled: bool = True

    # avançado
    headers_raw: str = ""       # uma linha por header, formato "Nome: valor"
    body: str = ""              # corpo para POST/PUT
    verify_ssl: bool = True
    fail_threshold: int = 2     # falhas consecutivas necessárias para confirmar queda
    retry_delay: int = 5        # segundos até a recheagem quando suspeito de falha
    slow_ms: int = 2000         # acima disso, marca como LENTO
    sound: str = ""             # som específico deste monitor; "" = usa o som padrão

    # estatísticas persistidas
    checks: int = 0
    oks: int = 0

    # runtime (não persistido)
    status: str = field(default=STATUS_UNKNOWN)
    latency_ms: int = field(default=0)
    last_check: str = field(default="—")
    detail: str = field(default="Aguardando primeira verificação")
    fails: int = field(default=0)
    down_since: float = field(default=0.0)
    _next_run: float = field(default=0.0)
    # amostras da sessão para os gráficos: (timestamp, latencia_ms, ok)
    samples: deque = field(default_factory=lambda: deque(maxlen=720))

    def to_dict(self):
        return {k: getattr(self, k) for k in PERSIST}

    @property
    def uptime(self):
        return (self.oks / self.checks * 100) if self.checks else 0.0

    def headers(self):
        """Converte o texto 'Nome: valor' por linha em dict. Ignora linhas vazias."""
        out = {"User-Agent": f"{APP_NAME}/{APP_VERSION}"}
        for line in (self.headers_raw or "").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or ":" not in line:
                continue
            k, v = line.split(":", 1)
            if k.strip():
                out[k.strip()] = v.strip()
        return out


def check_target(t: Target):
    """Executa a verificação. Retorna (ok, detail, latency_ms)."""
    started = time.perf_counter()
    elapsed = lambda: int((time.perf_counter() - started) * 1000)
    try:
        kwargs = dict(timeout=t.timeout, allow_redirects=True,
                      headers=t.headers(), verify=t.verify_ssl)
        if t.body and t.method.upper() in ("POST", "PUT", "PATCH"):
            kwargs["data"] = t.body.encode("utf-8")

        r = requests.request(t.method.upper(), t.url, **kwargs)
        latency = elapsed()

        if r.status_code != t.expected_status:
            return False, f"HTTP {r.status_code} (esperado {t.expected_status})", latency

        if t.expect_text:
            if t.method.upper() == "HEAD":
                return False, "HEAD não retorna corpo — verificação de texto impossível", latency
            if t.expect_text not in r.text:
                return False, f"Conteúdo esperado não encontrado: '{t.expect_text}'", latency

        return True, f"HTTP {r.status_code} OK", latency

    except requests.exceptions.SSLError as e:
        return False, f"Erro de SSL: {str(e)[:90]}", elapsed()
    except requests.exceptions.ConnectTimeout:
        return False, f"Timeout de conexão ({t.timeout}s)", t.timeout * 1000
    except requests.exceptions.ReadTimeout:
        return False, f"Timeout de leitura ({t.timeout}s)", t.timeout * 1000
    except requests.exceptions.TooManyRedirects:
        return False, "Excesso de redirecionamentos", elapsed()
    except requests.exceptions.ConnectionError:
        return False, "Falha de conexão / host inacessível", elapsed()
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:90]}", elapsed()


# ---------------------------------------------------------------- histórico
class History:
    """Log de incidentes em JSONL (uma linha por evento), à prova de corrida entre threads."""

    def __init__(self, path=HISTORY_FILE):
        self.path = path
        self._lock = threading.Lock()

    def log(self, event, target: Target, detail="", duration=None):
        rec = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "event": event,                 # "QUEDA" | "RECUPERACAO"
            "name": target.name,
            "url": target.url,
            "detail": detail,
            "duration_s": round(duration) if duration else None,
        }
        try:
            with self._lock, open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass  # log nunca deve derrubar o monitoramento
        return rec

    def read(self, limit=500):
        if not os.path.exists(self.path):
            return []
        out = []
        try:
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            out.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
        except Exception:
            return []
        return out[-limit:][::-1]


# ---------------------------------------------------------------- gráficos
# Paleta das séries — desenhada em Canvas nativo de propósito: sem matplotlib,
# o executável fica ~40 MB menor e não carrega dependência científica à toa.
SERIES = ["#3d7eff", "#22c55e", "#f59e0b", "#a855f7", "#ec4899",
          "#14b8a6", "#f97316", "#64748b"]


def cor_serie(i):
    return SERIES[i % len(SERIES)]


def cor_uptime(pct):
    if pct >= 99.0:
        return C_OK
    if pct >= 95.0:
        return C_WARN
    return C_FAIL


class Chart(tk.Canvas):
    """Base dos gráficos: cuida do fundo, do título e do redesenho ao redimensionar."""

    def __init__(self, master, titulo, height=180, **kw):
        super().__init__(master, bg=C_PANEL, highlightthickness=1,
                         highlightbackground=C_BORDER, height=height, **kw)
        self.titulo = titulo
        self.dados = None
        self.bind("<Configure>", lambda e: self.redraw())

    def set_data(self, dados):
        self.dados = dados
        self.redraw()

    def redraw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w < 40 or h < 40:
            return
        self.create_text(14, 12, text=self.titulo.upper(), anchor="w", fill=C_MUTED,
                         font=("Segoe UI", 8))
        self.draw(w, h)

    def vazio(self, w, h, msg="Sem dados ainda"):
        self.create_text(w // 2, h // 2, text=msg, fill=C_MUTED, font=("Segoe UI", 9))

    def draw(self, w, h):
        pass


class BarChart(Chart):
    """Barras horizontais com rótulo e valor. dados: [(rotulo, valor, cor, texto)]"""

    def draw(self, w, h):
        if not self.dados:
            return self.vazio(w, h)
        top, left, right = 32, 14, 14
        rotulo_w = min(150, max(70, int(w * 0.28)))
        valor_w = 62
        disp = self.dados[:8]
        espaco = h - top - 10
        alt = max(9, min(26, espaco // max(1, len(disp)) - 6))
        vmax = max([d[1] for d in disp] + [0.001])

        for i, (rot, val, cor, txt) in enumerate(disp):
            y = top + i * (alt + 6)
            if y + alt > h - 4:
                break
            self.create_text(left, y + alt / 2, text=rot[:22], anchor="w", fill=C_TEXT,
                             font=("Segoe UI", 8))
            x0 = left + rotulo_w
            x1 = w - right - valor_w
            if x1 <= x0:
                continue
            self.create_rectangle(x0, y, x1, y + alt, fill=C_PANEL_2, outline="")
            larg = (x1 - x0) * (val / vmax)
            if larg > 0:
                self.create_rectangle(x0, y, x0 + max(2, larg), y + alt, fill=cor, outline="")
            self.create_text(w - right, y + alt / 2, text=txt, anchor="e", fill=C_TEXT,
                             font=("Segoe UI", 8, "bold"))


class LineChart(Chart):
    """Linhas de latência no tempo. dados: [(nome, cor, [(ts, ms, ok)])]"""

    def draw(self, w, h):
        series = [s for s in (self.dados or []) if len(s[2]) >= 2]
        if not series:
            return self.vazio(w, h, "Aguardando amostras — inicie o monitoramento")

        pad_l, pad_r, pad_t, pad_b = 48, 12, 32, 30
        x0, x1 = pad_l, w - pad_r
        y0, y1 = pad_t, h - pad_b
        if x1 <= x0 + 10 or y1 <= y0 + 10:
            return

        todos = [p for _, _, pts in series for p in pts]
        tmin = min(p[0] for p in todos)
        tmax = max(p[0] for p in todos)
        vmax = max([p[1] for p in todos] + [1])
        vmax = vmax * 1.15
        dt = max(tmax - tmin, 1)

        # grade + escala
        for frac in (0, 0.5, 1.0):
            y = y1 - (y1 - y0) * frac
            self.create_line(x0, y, x1, y, fill=C_BORDER)
            self.create_text(x0 - 6, y, text=f"{int(vmax * frac)}", anchor="e",
                             fill=C_MUTED, font=("Segoe UI", 7))
        self.create_text(x0 - 6, y0 - 12, text="ms", anchor="e", fill=C_MUTED,
                         font=("Segoe UI", 7))
        self.create_text(x0, h - 12, text=datetime.fromtimestamp(tmin).strftime("%H:%M:%S"),
                         anchor="w", fill=C_MUTED, font=("Segoe UI", 7))
        self.create_text(x1, h - 12, text=datetime.fromtimestamp(tmax).strftime("%H:%M:%S"),
                         anchor="e", fill=C_MUTED, font=("Segoe UI", 7))

        px = lambda t: x0 + (x1 - x0) * ((t - tmin) / dt)
        py = lambda v: y1 - (y1 - y0) * min(1.0, v / vmax)

        for nome, cor, pts in series:
            coords = []
            for ts, ms, ok in pts:
                coords += [px(ts), py(ms)]
            if len(coords) >= 4:
                self.create_line(*coords, fill=cor, width=2, smooth=True)
            # marca as falhas com um X vermelho: latência sem contexto engana
            for ts, ms, ok in pts:
                if not ok:
                    x, y = px(ts), py(ms)
                    self.create_line(x - 3, y - 3, x + 3, y + 3, fill=C_FAIL, width=2)
                    self.create_line(x - 3, y + 3, x + 3, y - 3, fill=C_FAIL, width=2)

        # legenda
        lx = x0
        for nome, cor, _ in series[:6]:
            self.create_rectangle(lx, y0 - 20, lx + 8, y0 - 14, fill=cor, outline="")
            self.create_text(lx + 12, y0 - 17, text=nome[:16], anchor="w", fill=C_MUTED,
                             font=("Segoe UI", 7))
            lx += 26 + len(nome[:16]) * 5
            if lx > x1 - 40:
                break


class StackedBarChart(Chart):
    """Incidentes por monitor. dados: [(nome, quedas, lentidoes)]"""

    def draw(self, w, h):
        if not self.dados:
            return self.vazio(w, h)
        disp = self.dados[:8]
        top, left, right = 40, 14, 14
        rotulo_w = min(150, max(70, int(w * 0.28)))
        valor_w = 62
        espaco = h - top - 10
        alt = max(9, min(24, espaco // max(1, len(disp)) - 6))
        vmax = max([q + l for _, q, l in disp] + [1])

        self.create_rectangle(left + rotulo_w, 22, left + rotulo_w + 8, 30,
                              fill=C_FAIL, outline="")
        self.create_text(left + rotulo_w + 13, 26, text="quedas", anchor="w", fill=C_MUTED,
                         font=("Segoe UI", 7))
        self.create_rectangle(left + rotulo_w + 60, 22, left + rotulo_w + 68, 30,
                              fill=C_WARN, outline="")
        self.create_text(left + rotulo_w + 73, 26, text="lentidões", anchor="w",
                         fill=C_MUTED, font=("Segoe UI", 7))

        for i, (nome, quedas, lentos) in enumerate(disp):
            y = top + i * (alt + 6)
            if y + alt > h - 4:
                break
            self.create_text(left, y + alt / 2, text=nome[:22], anchor="w", fill=C_TEXT,
                             font=("Segoe UI", 8))
            x0 = left + rotulo_w
            x1 = w - right - valor_w
            if x1 <= x0:
                continue
            self.create_rectangle(x0, y, x1, y + alt, fill=C_PANEL_2, outline="")
            larg = x1 - x0
            wq = larg * (quedas / vmax)
            wl = larg * (lentos / vmax)
            if wq > 0:
                self.create_rectangle(x0, y, x0 + wq, y + alt, fill=C_FAIL, outline="")
            if wl > 0:
                self.create_rectangle(x0 + wq, y, x0 + wq + wl, y + alt, fill=C_WARN,
                                      outline="")
            self.create_text(w - right, y + alt / 2, text=f"{quedas} / {lentos}", anchor="e",
                             fill=C_TEXT, font=("Segoe UI", 8, "bold"))


# ---------------------------------------------------------------- card
class TargetCard(tk.Frame):
    def __init__(self, master, target: Target, on_edit, on_delete, on_toggle, on_check):
        super().__init__(master, bg=C_PANEL, highlightthickness=1,
                         highlightbackground=C_BORDER)
        self.target = target

        self.compacto = False
        self.bar = tk.Frame(self, bg=C_IDLE, width=5)
        self.bar.pack(side="left", fill="y")

        body = tk.Frame(self, bg=C_PANEL)
        body.pack(side="left", fill="both", expand=True, padx=14, pady=11)
        self.body = body

        top = tk.Frame(body, bg=C_PANEL)
        top.pack(fill="x")
        self.top = top

        self.dot = tk.Canvas(top, width=11, height=11, bg=C_PANEL, highlightthickness=0)
        self.dot.pack(side="left", pady=(4, 0))
        self._dot_id = self.dot.create_oval(1, 1, 10, 10, fill=C_IDLE, outline="")

        self.lbl_name = tk.Label(top, text=target.name, bg=C_PANEL, fg=C_TEXT,
                                 font=("Segoe UI", 11, "bold"))
        self.lbl_name.pack(side="left", padx=(8, 8))

        self.lbl_kind = tk.Label(top, text=target.kind, bg=C_PANEL_2, fg=C_MUTED,
                                 font=("Segoe UI", 8), padx=6, pady=1)
        self.lbl_kind.pack(side="left")

        self.lbl_auth = tk.Label(top, text="", bg=C_PANEL_2, fg=C_MUTED,
                                 font=("Segoe UI", 8), padx=6, pady=1)
        self.lbl_snd = tk.Label(top, text="", bg=C_PANEL_2, fg=C_MUTED,
                                font=("Segoe UI", 8), padx=6, pady=1)

        self.lbl_status = tk.Label(top, text=STATUS_UNKNOWN, bg=C_PANEL, fg=C_IDLE,
                                   font=("Segoe UI", 9, "bold"))
        self.lbl_status.pack(side="right")

        self.lbl_url = tk.Label(body, text=target.url, bg=C_PANEL, fg=C_MUTED,
                                font=("Consolas", 8), anchor="w")
        self.lbl_url.pack(fill="x", pady=(3, 0))

        self.lbl_detail = tk.Label(body, text=target.detail, bg=C_PANEL, fg=C_MUTED,
                                   font=("Segoe UI", 8), anchor="w")
        self.lbl_detail.pack(fill="x", pady=(4, 0))

        foot = tk.Frame(body, bg=C_PANEL)
        foot.pack(fill="x", pady=(7, 0))

        self.lbl_meta = tk.Label(foot, text="", bg=C_PANEL, fg=C_MUTED, font=("Segoe UI", 8))
        self.lbl_meta.pack(side="left")

        self.acoes = []
        for txt, cmd in (("Testar", lambda: on_check(target)),
                         ("Editar", lambda: on_edit(target)),
                         ("Remover", lambda: on_delete(target))):
            b = tk.Label(foot, text=txt, bg=C_PANEL, fg=C_ACCENT,
                         font=("Segoe UI", 8, "underline"), cursor="hand2")
            b.pack(side="right", padx=(10, 0))
            b.bind("<Button-1>", lambda e, c=cmd: c())
            self.acoes.append(b)

        self.btn_toggle = tk.Label(foot, text="", bg=C_PANEL, fg=C_MUTED,
                                   font=("Segoe UI", 8, "underline"), cursor="hand2")
        self.btn_toggle.pack(side="right", padx=(10, 0))
        self.btn_toggle.bind("<Button-1>", lambda e: on_toggle(target))
        self.acoes.append(self.btn_toggle)

        self.refresh()

    def refresh(self):
        t = self.target
        color = STATUS_COLOR.get(t.status, C_IDLE)
        self.bar.configure(bg=color)
        self.dot.itemconfig(self._dot_id, fill=color)
        self.lbl_status.configure(text=t.status, fg=color)
        self.lbl_name.configure(text=t.name)
        self.lbl_url.configure(text=t.url)
        self.lbl_detail.configure(
            text=t.detail,
            fg=C_FAIL if t.status == STATUS_OFFLINE
            else C_WARN if t.status in (STATUS_UNSTABLE, STATUS_SLOW) else C_MUTED)
        self.lbl_kind.configure(text=t.kind)
        self.btn_toggle.configure(text="Pausar" if t.enabled else "Retomar")

        if t.headers_raw.strip():
            self.lbl_auth.configure(text="AUTH")
            self.lbl_auth.pack(side="left", padx=(5, 0))
        else:
            self.lbl_auth.pack_forget()

        if t.sound.strip():
            falta = not os.path.exists(t.sound)
            self.lbl_snd.configure(text=f"♪ {os.path.basename(t.sound)}",
                                   fg=C_WARN if falta else C_MUTED)
            self.lbl_snd.pack(side="left", padx=(5, 0))
        else:
            self.lbl_snd.pack_forget()

        if self.compacto:
            meta = f"{t.latency_ms}ms · {t.last_check}"
            if t.checks:
                meta += f" · {t.uptime:.1f}%"
            if t.status == STATUS_OFFLINE and t.down_since:
                meta += f" · fora {fmt_dur(time.time() - t.down_since)}"
        else:
            meta = f"{t.latency_ms} ms   ·   {t.last_check}"
            if t.checks:
                meta += f"   ·   uptime {t.uptime:.2f}%   ·   {t.checks} checks"
            if t.status == STATUS_OFFLINE and t.down_since:
                meta += f"   ·   fora há {fmt_dur(time.time() - t.down_since)}"
        self.lbl_meta.configure(text=meta)

    def set_compact(self, c):
        """Modo compacto: some a URL e encolhe o resto — em um quarto de tela o que
        importa é nome, estado e o motivo da falha."""
        self.compacto = c
        if c:
            self.lbl_url.pack_forget()
        elif not self.lbl_url.winfo_ismapped():
            self.lbl_url.pack(fill="x", pady=(3, 0), after=self.top)
        self.body.pack_configure(padx=9 if c else 14, pady=6 if c else 11)
        self.lbl_name.configure(font=("Segoe UI", 9 if c else 11, "bold"))
        self.lbl_status.configure(font=("Segoe UI", 8 if c else 9, "bold"))
        self.lbl_detail.configure(font=("Segoe UI", 7 if c else 8))
        self.lbl_meta.configure(font=("Segoe UI", 7 if c else 8))
        for b in self.acoes:
            b.configure(font=("Segoe UI", 7 if c else 8, "underline"))
            b.pack_configure(padx=(5, 0) if c else (10, 0))
        self.refresh()

    def set_flash(self, on):
        bg = C_ALARM_BG if on else C_PANEL
        self.configure(bg=bg)
        for w in self.winfo_children():
            self._tint(w, bg)

    def _tint(self, widget, bg):
        if widget is self.bar:
            return
        try:
            if widget.cget("bg") in (C_PANEL, C_ALARM_BG):
                widget.configure(bg=bg)
        except tk.TclError:
            pass
        for c in widget.winfo_children():
            self._tint(c, bg)


def fmt_dur(seconds):
    s = int(seconds or 0)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}min {s % 60}s"
    return f"{s // 3600}h {(s % 3600) // 60}min"


# ---------------------------------------------------------------- seletor de som
class SoundPicker(tk.Frame):
    """Campo de escolha de arquivo de áudio: caminho + Procurar + Testar + Limpar."""

    def __init__(self, master, alarm: Alarm, value="", empty_label="(usar som padrão)",
                 bg=C_BG):
        super().__init__(master, bg=bg)
        self.alarm = alarm
        self.empty_label = empty_label
        self.var = tk.StringVar(value=value)

        e = tk.Entry(self, textvariable=self.var, bg=C_PANEL_2, fg=C_TEXT,
                     insertbackground=C_TEXT, relief="flat", font=("Consolas", 8),
                     highlightthickness=1, highlightbackground=C_BORDER,
                     highlightcolor=C_ACCENT)
        e.pack(side="left", fill="x", expand=True, ipady=4)

        for txt, cmd in (("Limpar", self._clear), ("Testar", self._test),
                         ("Procurar…", self._browse)):
            tk.Button(self, text=txt, command=cmd, bg=C_PANEL_2, fg=C_TEXT, relief="flat",
                      padx=10, pady=3, font=("Segoe UI", 8), activebackground=C_BORDER,
                      cursor="hand2").pack(side="right", padx=(6, 0))

        self.lbl = tk.Label(master, text="", bg=bg, fg=C_MUTED, font=("Segoe UI", 8),
                            anchor="w")
        self._sync()
        self.var.trace_add("write", lambda *_: self._sync())

    def get(self):
        return self.var.get().strip()

    def _sync(self):
        p = self.get()
        if not p:
            self.lbl.configure(text=self.empty_label, fg=C_MUTED)
        elif not os.path.exists(p):
            self.lbl.configure(text="⚠  arquivo não encontrado — o bipe padrão será usado",
                               fg=C_WARN)
        elif not sound_is_supported(p):
            self.lbl.configure(text="⚠  formato não suportado — use WAV, MP3, WMA ou MIDI",
                               fg=C_WARN)
        else:
            self.lbl.configure(text=f"✓  {os.path.basename(p)}", fg=C_OK)

    def _browse(self):
        p = filedialog.askopenfilename(
            parent=self.winfo_toplevel(), title="Escolha o arquivo de som do alarme",
            filetypes=[("Áudio", "*.wav *.mp3 *.wma *.mid *.midi"),
                       ("WAV", "*.wav"), ("MP3", "*.mp3"), ("Todos", "*.*")])
        if p:
            self.var.set(p)

    def _clear(self):
        self.var.set("")

    def _test(self):
        p = self.get()
        top = self.winfo_toplevel()
        if not p:
            threading.Thread(target=self._test_tone, daemon=True).start()
            return
        if not os.path.exists(p):
            messagebox.showwarning(APP_NAME, "Arquivo não encontrado.", parent=top)
            return
        threading.Thread(target=self._test_file, args=(p, top), daemon=True).start()

    def _test_tone(self):
        self.alarm._play(880, 220)
        self.alarm._play(660, 220)

    def _test_file(self, p, top):
        ok = self.alarm.play_file(p, interruptible=False)
        if not ok:
            top.after(0, lambda: messagebox.showwarning(
                APP_NAME,
                "Não foi possível tocar este arquivo.\n\nEm caso de alarme, o bipe padrão "
                "seria usado no lugar.\n\nFormatos suportados: WAV, MP3, WMA, MIDI.",
                parent=top))


# ---------------------------------------------------------------- som padrão
class SoundSettingsDialog(tk.Toplevel):
    """Configura os sons dos dois níveis de alerta: vermelho (queda) e amarelo (lentidão)."""

    def __init__(self, master, alarm: Alarm, default_sound, warn_sound, warn_enabled):
        super().__init__(master)
        self.result = None
        self.title("Sons do alarme")
        self.configure(bg=C_BG)
        self.resizable(False, False)
        self.transient(master)

        frm = tk.Frame(self, bg=C_BG, padx=22, pady=18)
        frm.pack(fill="both", expand=True)

        # ---- vermelho
        head = tk.Frame(frm, bg=C_BG)
        head.pack(fill="x", anchor="w")
        tk.Frame(head, bg=C_FAIL, width=4, height=18).pack(side="left", padx=(0, 8))
        tk.Label(head, text="Alarme vermelho — queda confirmada", bg=C_BG, fg=C_TEXT,
                 font=("Segoe UI", 11, "bold")).pack(side="left")
        tk.Label(frm, text="Toca em repetição até a recuperação ou o reconhecimento.\n"
                           "Usado por todo monitor que não tiver um som específico.",
                 bg=C_BG, fg=C_MUTED, font=("Segoe UI", 9),
                 justify="left").pack(anchor="w", pady=(4, 10))
        self.picker = SoundPicker(frm, alarm, default_sound, empty_label="(bipe embutido)")
        self.picker.pack(fill="x")
        self.picker.lbl.pack(anchor="w", pady=(6, 0))

        tk.Frame(frm, bg=C_BORDER, height=1).pack(fill="x", pady=18)

        # ---- amarelo
        head2 = tk.Frame(frm, bg=C_BG)
        head2.pack(fill="x", anchor="w")
        tk.Frame(head2, bg=C_WARN, width=4, height=18).pack(side="left", padx=(0, 8))
        tk.Label(head2, text="Aviso amarelo — link lento ou instável", bg=C_BG, fg=C_TEXT,
                 font=("Segoe UI", 11, "bold")).pack(side="left")
        tk.Label(frm, text="Toque único, não fica repetindo — a tela também não pisca.\n"
                           "O mesmo monitor não repete o toque antes de 60 segundos.",
                 bg=C_BG, fg=C_MUTED, font=("Segoe UI", 9),
                 justify="left").pack(anchor="w", pady=(4, 10))

        self.warn_on = tk.BooleanVar(value=warn_enabled)
        tk.Checkbutton(frm, text="Tocar som ao detectar lentidão ou instabilidade",
                       variable=self.warn_on, bg=C_BG, fg=C_TEXT, selectcolor=C_PANEL_2,
                       activebackground=C_BG, activeforeground=C_TEXT,
                       font=("Segoe UI", 9), highlightthickness=0,
                       bd=0).pack(anchor="w", pady=(0, 8))
        self.warn_picker = SoundPicker(frm, alarm, warn_sound,
                                       empty_label="(toque embutido suave)")
        self.warn_picker.pack(fill="x")
        self.warn_picker.lbl.pack(anchor="w", pady=(6, 0))

        tk.Label(frm, text="Formatos: WAV, MP3, WMA e MIDI.  Se o arquivo sumir ou falhar, "
                           "o som embutido\nassume automaticamente — o alarme nunca fica mudo.",
                 bg=C_BG, fg=C_MUTED, font=("Segoe UI", 8),
                 justify="left").pack(anchor="w", pady=(14, 0))

        btns = tk.Frame(frm, bg=C_BG)
        btns.pack(fill="x", pady=(18, 0))
        tk.Button(btns, text="Cancelar", command=self.destroy, bg=C_PANEL_2, fg=C_TEXT,
                  relief="flat", padx=16, pady=6, font=("Segoe UI", 9),
                  activebackground=C_BORDER, cursor="hand2").pack(side="right", padx=(8, 0))
        tk.Button(btns, text="Salvar", command=self._save, bg=C_ACCENT, fg="white",
                  relief="flat", padx=20, pady=6, font=("Segoe UI", 9, "bold"),
                  activebackground="#2c6ae0", cursor="hand2").pack(side="right")

        self.bind("<Escape>", lambda e: self.destroy())
        self.update_idletasks()
        x = master.winfo_rootx() + (master.winfo_width() - self.winfo_width()) // 2
        self.geometry(f"+{max(x, 0)}+{max(master.winfo_rooty() + 40, 0)}")
        self.grab_set()
        self.wait_window()

    def _save(self):
        self.result = {"default_sound": self.picker.get(),
                       "warn_sound": self.warn_picker.get(),
                       "warn_enabled": bool(self.warn_on.get())}
        self.destroy()


# ---------------------------------------------------------------- configurações
class SettingsDialog(tk.Toplevel):
    """Configuração do alerta amarelo e da janela."""

    def __init__(self, master, cfg: dict):
        super().__init__(master)
        self.result = None
        self.app = master
        self.title("Configurações")
        self.configure(bg=C_BG)
        self.resizable(False, False)
        self.transient(master)

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=16, pady=(16, 0))
        t_am = tk.Frame(nb, bg=C_BG, padx=18, pady=14)
        t_jan = tk.Frame(nb, bg=C_BG, padx=18, pady=14)
        nb.add(t_am, text="  Alerta amarelo  ")
        nb.add(t_jan, text="  Janela  ")

        # ---------- alerta amarelo
        head = tk.Frame(t_am, bg=C_BG)
        head.grid(row=0, column=0, columnspan=2, sticky="w")
        tk.Frame(head, bg=C_WARN, width=4, height=18).pack(side="left", padx=(0, 8))
        tk.Label(head, text="Alerta amarelo — lentidão e instabilidade", bg=C_BG,
                 fg=C_TEXT, font=("Segoe UI", 11, "bold")).pack(side="left")

        self.v = {
            "warn_on": tk.BooleanVar(value=cfg["warn_alert_enabled"]),
            "warn_unstable": tk.BooleanVar(value=cfg["warn_on_unstable"]),
            "warn_banner": tk.BooleanVar(value=cfg["warn_banner_enabled"]),
            "warn_sound_on": tk.BooleanVar(value=cfg["warn_enabled"]),
            "slow_ms": tk.StringVar(value=str(cfg["default_slow_ms"])),
            "cooldown": tk.StringVar(value=str(cfg["warn_cooldown"])),
        }

        self._chk(t_am, 1, "Ativar o alerta amarelo",
                  "warn_on", "Desmarcado, links lentos continuam marcados no card, "
                             "mas sem banner nem som.")
        self._chk(t_am, 3, "Mostrar banner amarelo no topo", "warn_banner")
        self._chk(t_am, 4, "Tratar link instável como amarelo",
                  "warn_unstable", "Instável = falhou, mas ainda não confirmou a queda.")
        self._chk(t_am, 6, "Tocar som ao entrar em amarelo", "warn_sound_on")

        tk.Frame(t_am, bg=C_BORDER, height=1).grid(row=7, column=0, columnspan=2,
                                                   sticky="ew", pady=12)
        self._campo(t_am, 8, "Limite de lentidão padrão (ms)", "slow_ms",
                    "Vale para monitores NOVOS. Cada monitor pode ter o seu, na aba Avançado.")
        self._campo(t_am, 10, "Intervalo mínimo entre toques (s)", "cooldown",
                    "Evita que um link oscilante vire uma sequência de toques.")

        tk.Button(t_am, text="Aplicar este limite a TODOS os monitores",
                  command=self._aplicar_todos, bg=C_PANEL_2, fg=C_TEXT, relief="flat",
                  padx=12, pady=5, font=("Segoe UI", 8), activebackground=C_BORDER,
                  cursor="hand2").grid(row=12, column=0, columnspan=2, sticky="w", pady=(10, 0))

        # ---------- janela
        tk.Label(t_jan, text="Posição e tamanho", bg=C_BG, fg=C_TEXT,
                 font=("Segoe UI", 11, "bold")).pack(anchor="w")
        tk.Label(t_jan, text="Encaixa a janela em um quarto da tela, no canto escolhido.",
                 bg=C_BG, fg=C_MUTED, font=("Segoe UI", 9)).pack(anchor="w", pady=(4, 10))

        grade = tk.Frame(t_jan, bg=C_BG)
        grade.pack(anchor="w")
        for i, (rot, canto) in enumerate((("↖  Sup. esquerdo", "cima-esq"),
                                          ("↗  Sup. direito", "cima-dir"),
                                          ("↙  Inf. esquerdo", "baixo-esq"),
                                          ("↘  Inf. direito", "baixo-dir"))):
            tk.Button(grade, text=rot, command=lambda c=canto: self.app._snap(c),
                      bg=C_PANEL_2, fg=C_TEXT, relief="flat", padx=14, pady=8,
                      font=("Segoe UI", 9), activebackground=C_BORDER,
                      cursor="hand2", width=15, anchor="w").grid(
                row=i // 2, column=i % 2, padx=(0, 8), pady=(0, 8))

        self.v["topmost"] = tk.BooleanVar(value=cfg["topmost"])
        tk.Checkbutton(t_jan, text="Manter sempre visível sobre as outras janelas",
                       variable=self.v["topmost"], bg=C_BG, fg=C_TEXT,
                       selectcolor=C_PANEL_2, activebackground=C_BG,
                       activeforeground=C_TEXT, font=("Segoe UI", 9),
                       highlightthickness=0, bd=0).pack(anchor="w", pady=(10, 0))
        self.v["remember"] = tk.BooleanVar(value=cfg["remember_geometry"])
        tk.Checkbutton(t_jan, text="Lembrar posição e tamanho ao reabrir",
                       variable=self.v["remember"], bg=C_BG, fg=C_TEXT,
                       selectcolor=C_PANEL_2, activebackground=C_BG,
                       activeforeground=C_TEXT, font=("Segoe UI", 9),
                       highlightthickness=0, bd=0).pack(anchor="w", pady=(4, 0))
        tk.Frame(t_jan, bg=C_BORDER, height=1).pack(fill="x", pady=14)
        tk.Label(t_jan, text="Inicialização", bg=C_BG, fg=C_TEXT,
                 font=("Segoe UI", 11, "bold")).pack(anchor="w")

        # o registro do Windows é a fonte da verdade, não o arquivo de configuração
        self.v["with_windows"] = tk.BooleanVar(value=bool(startup_get()))
        chk = tk.Checkbutton(t_jan, text="Iniciar junto com o Windows",
                             variable=self.v["with_windows"], bg=C_BG, fg=C_TEXT,
                             selectcolor=C_PANEL_2, activebackground=C_BG,
                             activeforeground=C_TEXT, font=("Segoe UI", 9),
                             highlightthickness=0, bd=0)
        chk.pack(anchor="w", pady=(6, 0))

        if IS_WIN:
            congelado = getattr(sys, "frozen", False)
            alvo = (os.path.basename(sys.executable) if congelado
                    else os.path.basename(os.path.abspath(__file__)))
            ajuda = f"Abre sozinho no logon deste usuário ({os.getlogin()}).\nRegistra: {alvo}"
            if not congelado:
                ajuda += ("\n⚠  Rodando pelo código-fonte: se mover a pasta, refaça a\n"
                          "     opção. Com o .exe é mais simples de manter.")
            tk.Label(t_jan, text=ajuda, bg=C_BG, fg=C_MUTED, font=("Segoe UI", 8),
                     justify="left").pack(anchor="w", padx=(22, 0))
            tk.Label(t_jan, text="Não exige administrador — vale só para o seu usuário.",
                     bg=C_BG, fg=C_MUTED, font=("Segoe UI", 8),
                     justify="left").pack(anchor="w", padx=(22, 0))
        else:
            chk.configure(state="disabled")
            tk.Label(t_jan, text="Disponível apenas no Windows.", bg=C_BG, fg=C_MUTED,
                     font=("Segoe UI", 8)).pack(anchor="w", padx=(22, 0))

        self.v["auto_start"] = tk.BooleanVar(value=cfg["auto_start"])
        tk.Checkbutton(t_jan, text="Iniciar o monitoramento automaticamente ao abrir",
                       variable=self.v["auto_start"], bg=C_BG, fg=C_TEXT,
                       selectcolor=C_PANEL_2, activebackground=C_BG,
                       activeforeground=C_TEXT, font=("Segoe UI", 9),
                       highlightthickness=0, bd=0).pack(anchor="w", pady=(10, 0))
        tk.Label(t_jan, text="Se a máquina reiniciar, o monitoramento volta sozinho\n"
                             "sem depender de alguém clicar em Iniciar.",
                 bg=C_BG, fg=C_MUTED, font=("Segoe UI", 8),
                 justify="left").pack(anchor="w", padx=(22, 0))
        tk.Label(t_jan, text="As duas juntas: liga o computador → já está monitorando.",
                 bg=C_BG, fg=C_ACCENT, font=("Segoe UI", 8, "bold"),
                 justify="left").pack(anchor="w", padx=(22, 0), pady=(6, 0))
        tk.Label(t_jan, text="A interface entra em modo compacto sozinha quando a janela\n"
                             "fica pequena: fontes menores, botões em ícone e URLs ocultas.",
                 bg=C_BG, fg=C_MUTED, font=("Segoe UI", 8),
                 justify="left").pack(anchor="w", pady=(14, 0))

        btns = tk.Frame(self, bg=C_BG)
        btns.pack(fill="x", padx=34, pady=16)
        tk.Button(btns, text="Cancelar", command=self.destroy, bg=C_PANEL_2, fg=C_TEXT,
                  relief="flat", padx=16, pady=6, font=("Segoe UI", 9),
                  activebackground=C_BORDER, cursor="hand2").pack(side="right", padx=(8, 0))
        tk.Button(btns, text="Salvar", command=self._save, bg=C_ACCENT, fg="white",
                  relief="flat", padx=20, pady=6, font=("Segoe UI", 9, "bold"),
                  activebackground="#2c6ae0", cursor="hand2").pack(side="right")

        self.bind("<Escape>", lambda e: self.destroy())
        self.update_idletasks()
        x = master.winfo_rootx() + (master.winfo_width() - self.winfo_width()) // 2
        self.geometry(f"+{max(x, 0)}+{max(master.winfo_rooty() + 50, 0)}")
        self.grab_set()
        self.wait_window()

    def _chk(self, parent, row, texto, key, ajuda=None):
        tk.Checkbutton(parent, text=texto, variable=self.v[key], bg=C_BG, fg=C_TEXT,
                       selectcolor=C_PANEL_2, activebackground=C_BG,
                       activeforeground=C_TEXT, font=("Segoe UI", 9),
                       highlightthickness=0, bd=0).grid(row=row, column=0, columnspan=2,
                                                        sticky="w", pady=(8, 0))
        if ajuda:
            tk.Label(parent, text=ajuda, bg=C_BG, fg=C_MUTED, font=("Segoe UI", 8),
                     justify="left").grid(row=row + 1, column=0, columnspan=2,
                                          sticky="w", padx=(22, 0))

    def _campo(self, parent, row, texto, key, ajuda=None):
        tk.Label(parent, text=texto, bg=C_BG, fg=C_MUTED,
                 font=("Segoe UI", 9)).grid(row=row, column=0, sticky="w", pady=4)
        tk.Entry(parent, textvariable=self.v[key], width=10, bg=C_PANEL_2, fg=C_TEXT,
                 insertbackground=C_TEXT, relief="flat", font=("Segoe UI", 9),
                 highlightthickness=1, highlightbackground=C_BORDER,
                 highlightcolor=C_ACCENT).grid(row=row, column=1, sticky="w",
                                               padx=(14, 0), ipady=3)
        if ajuda:
            tk.Label(parent, text=ajuda, bg=C_BG, fg=C_MUTED, font=("Segoe UI", 8),
                     justify="left").grid(row=row + 1, column=0, columnspan=2, sticky="w")

    def _nums(self):
        try:
            return max(0, int(self.v["slow_ms"].get())), max(0, int(self.v["cooldown"].get()))
        except ValueError:
            messagebox.showwarning(APP_NAME, "Limite e intervalo devem ser números inteiros.",
                                   parent=self)
            return None

    def _aplicar_todos(self):
        n = self._nums()
        if not n:
            return
        slow, _ = n
        if not self.app.targets:
            messagebox.showinfo(APP_NAME, "Não há monitores cadastrados.", parent=self)
            return
        if messagebox.askyesno(APP_NAME, f"Definir o limite de lentidão de TODOS os "
                                         f"{len(self.app.targets)} monitores para {slow} ms?",
                               parent=self):
            for t in self.app.targets:
                t.slow_ms = slow
            self.app._save()
            self.app._rebuild()
            messagebox.showinfo(APP_NAME, "Limite aplicado a todos os monitores.", parent=self)

    def _save(self):
        n = self._nums()
        if not n:
            return
        slow, cooldown = n
        self.result = {
            "warn_alert_enabled": bool(self.v["warn_on"].get()),
            "warn_banner_enabled": bool(self.v["warn_banner"].get()),
            "warn_on_unstable": bool(self.v["warn_unstable"].get()),
            "warn_enabled": bool(self.v["warn_sound_on"].get()),
            "default_slow_ms": slow,
            "warn_cooldown": cooldown,
            "topmost": bool(self.v["topmost"].get()),
            "remember_geometry": bool(self.v["remember"].get()),
            "auto_start": bool(self.v["auto_start"].get()),
        }

        # o registro só é tocado se a opção realmente mudou
        quer = bool(self.v["with_windows"].get())
        if IS_WIN and quer != bool(startup_get()):
            ok_reg, erro = startup_set(quer)
            if not ok_reg:
                messagebox.showerror(APP_NAME, erro, parent=self)
                return
            messagebox.showinfo(
                APP_NAME,
                "O programa vai abrir sozinho no próximo logon do Windows."
                if quer else "O programa não abrirá mais junto com o Windows.",
                parent=self)
        self.destroy()


# ---------------------------------------------------------------- diálogo
class TargetDialog(tk.Toplevel):
    def __init__(self, master, target: Target = None, alarm: Alarm = None,
                 default_sound="", default_slow_ms=2000):
        super().__init__(master)
        self.result = None
        self.alarm = alarm
        self.default_sound = default_sound
        self.title("Editar monitor" if target else "Novo monitor")
        self.configure(bg=C_BG)
        self.resizable(False, False)
        self.transient(master)

        # monitor novo já nasce com o limite de lentidão configurado nas Configurações
        t = target or Target(name="", url="https://", slow_ms=default_slow_ms)

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=16, pady=(16, 0))
        tab_geral = tk.Frame(nb, bg=C_BG, padx=18, pady=14)
        tab_adv = tk.Frame(nb, bg=C_BG, padx=18, pady=14)
        nb.add(tab_geral, text="  Geral  ")
        nb.add(tab_adv, text="  Avançado  ")

        self.vars = {
            "name": tk.StringVar(value=t.name),
            "url": tk.StringVar(value=t.url),
            "kind": tk.StringVar(value=t.kind),
            "method": tk.StringVar(value=t.method),
            "expected_status": tk.StringVar(value=str(t.expected_status)),
            "expect_text": tk.StringVar(value=t.expect_text),
            "interval": tk.StringVar(value=str(t.interval)),
            "timeout": tk.StringVar(value=str(t.timeout)),
            "fail_threshold": tk.StringVar(value=str(t.fail_threshold)),
            "retry_delay": tk.StringVar(value=str(t.retry_delay)),
            "slow_ms": tk.StringVar(value=str(t.slow_ms)),
            "verify_ssl": tk.BooleanVar(value=t.verify_ssl),
        }

        self._rows(tab_geral, [
            ("Nome", "name", None),
            ("URL", "url", None),
            ("Tipo", "kind", ["Link", "API"]),
            ("Método HTTP", "method", ["GET", "POST", "HEAD", "PUT", "PATCH", "OPTIONS"]),
            ("Status esperado", "expected_status", None),
            ("Texto esperado (opcional)", "expect_text", None),
            ("Intervalo (s)", "interval", None),
            ("Timeout (s)", "timeout", None),
        ])

        self._rows(tab_adv, [
            ("Falhas p/ confirmar queda", "fail_threshold", None),
            ("Espera entre tentativas (s)", "retry_delay", None),
            ("Marcar LENTO acima de (ms)", "slow_ms", None),
        ])
        tk.Checkbutton(tab_adv, text="Validar certificado SSL",
                       variable=self.vars["verify_ssl"], bg=C_BG, fg=C_TEXT,
                       selectcolor=C_PANEL_2, activebackground=C_BG,
                       activeforeground=C_TEXT, font=("Segoe UI", 9),
                       highlightthickness=0, bd=0).grid(row=3, column=0, columnspan=2,
                                                        sticky="w", pady=(6, 2))
        tk.Label(tab_adv, text="(desmarque para certificado autoassinado interno)",
                 bg=C_BG, fg=C_MUTED, font=("Segoe UI", 8)).grid(row=4, column=0,
                                                                 columnspan=2, sticky="w")

        tk.Label(tab_adv, text="Headers — um por linha, formato  Nome: valor",
                 bg=C_BG, fg=C_MUTED, font=("Segoe UI", 9)).grid(row=5, column=0, columnspan=2,
                                                                 sticky="w", pady=(14, 4))
        self.txt_headers = self._text(tab_adv, t.headers_raw, 4)
        self.txt_headers.grid(row=6, column=0, columnspan=2, sticky="ew")
        tk.Label(tab_adv, text="ex.:  Authorization: Bearer eyJhbGc...",
                 bg=C_BG, fg=C_MUTED, font=("Consolas", 8)).grid(row=7, column=0,
                                                                 columnspan=2, sticky="w", pady=(3, 0))

        tk.Label(tab_adv, text="Corpo da requisição (POST/PUT/PATCH)",
                 bg=C_BG, fg=C_MUTED, font=("Segoe UI", 9)).grid(row=8, column=0, columnspan=2,
                                                                 sticky="w", pady=(14, 4))
        self.txt_body = self._text(tab_adv, t.body, 4)
        self.txt_body.grid(row=9, column=0, columnspan=2, sticky="ew")

        # ---- som específico deste monitor
        tk.Label(tab_adv, text="Som do alarme deste monitor", bg=C_BG, fg=C_MUTED,
                 font=("Segoe UI", 9)).grid(row=10, column=0, columnspan=2, sticky="w",
                                            pady=(14, 4))
        empty = (f"(usar o som padrão: {os.path.basename(default_sound)})"
                 if default_sound else "(usar o som padrão: bipe embutido)")
        self.sound = SoundPicker(tab_adv, alarm, t.sound, empty_label=empty)
        self.sound.grid(row=11, column=0, columnspan=2, sticky="ew")
        self.sound.lbl.grid(row=12, column=0, columnspan=2, sticky="w", pady=(5, 0))

        btns = tk.Frame(self, bg=C_BG)
        btns.pack(fill="x", padx=34, pady=16)
        tk.Button(btns, text="Cancelar", command=self.destroy, bg=C_PANEL_2, fg=C_TEXT,
                  relief="flat", padx=16, pady=6, font=("Segoe UI", 9),
                  activebackground=C_BORDER, cursor="hand2").pack(side="right", padx=(8, 0))
        tk.Button(btns, text="Salvar", command=self._save, bg=C_ACCENT, fg="white",
                  relief="flat", padx=20, pady=6, font=("Segoe UI", 9, "bold"),
                  activebackground="#2c6ae0", cursor="hand2").pack(side="right")

        self.bind("<Escape>", lambda e: self.destroy())
        self.update_idletasks()
        x = master.winfo_rootx() + (master.winfo_width() - self.winfo_width()) // 2
        y = master.winfo_rooty() + 60
        self.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        self.grab_set()
        self.wait_window()

    def _text(self, parent, value, height):
        w = tk.Text(parent, height=height, bg=C_PANEL_2, fg=C_TEXT, insertbackground=C_TEXT,
                    relief="flat", font=("Consolas", 9), wrap="none",
                    highlightthickness=1, highlightbackground=C_BORDER, highlightcolor=C_ACCENT)
        w.insert("1.0", value or "")
        return w

    def _rows(self, parent, rows):
        parent.columnconfigure(1, weight=1)
        for i, (label, key, choices) in enumerate(rows):
            tk.Label(parent, text=label, bg=C_BG, fg=C_MUTED, font=("Segoe UI", 9),
                     anchor="w").grid(row=i, column=0, sticky="w", pady=5)
            if choices:
                w = ttk.Combobox(parent, textvariable=self.vars[key], values=choices,
                                 state="readonly", width=32)
            else:
                w = tk.Entry(parent, textvariable=self.vars[key], width=34, bg=C_PANEL_2,
                             fg=C_TEXT, insertbackground=C_TEXT, relief="flat",
                             font=("Segoe UI", 9), highlightthickness=1,
                             highlightbackground=C_BORDER, highlightcolor=C_ACCENT)
            w.grid(row=i, column=1, sticky="ew", padx=(14, 0), pady=5, ipady=3)

    def _warn(self, msg):
        messagebox.showwarning(APP_NAME, msg, parent=self)

    def _save(self):
        v = {k: (var.get() if isinstance(var, tk.BooleanVar) else var.get().strip())
             for k, var in self.vars.items()}
        headers_raw = self.txt_headers.get("1.0", "end").strip()
        body = self.txt_body.get("1.0", "end").strip()

        if not v["name"]:
            return self._warn("Informe um nome.")
        if not v["url"].startswith(("http://", "https://")):
            return self._warn("A URL deve começar com http:// ou https://")
        try:
            status = int(v["expected_status"])
            interval = max(5, int(v["interval"]))
            timeout = max(1, int(v["timeout"]))
            threshold = max(1, int(v["fail_threshold"]))
            retry = max(1, int(v["retry_delay"]))
            slow = max(0, int(v["slow_ms"]))
        except ValueError:
            return self._warn("Status, intervalo, timeout, falhas, espera e limite de "
                              "lentidão devem ser números inteiros.")
        if v["method"] == "HEAD" and v["expect_text"]:
            return self._warn("O método HEAD não retorna corpo de resposta, então não é "
                              "possível verificar texto.\n\nUse GET ou remova o texto esperado.")
        for line in headers_raw.splitlines():
            if line.strip() and not line.strip().startswith("#") and ":" not in line:
                return self._warn(f"Header inválido:\n\n{line}\n\nUse o formato  Nome: valor")

        snd = self.sound.get()
        if snd and not os.path.exists(snd):
            if not messagebox.askyesno(
                    APP_NAME,
                    f"O arquivo de som não existe:\n\n{snd}\n\nSalvar assim mesmo? "
                    "O bipe padrão será usado enquanto ele não estiver disponível.",
                    parent=self):
                return

        self.result = Target(
            name=v["name"], url=v["url"], kind=v["kind"], method=v["method"],
            expected_status=status, expect_text=v["expect_text"], interval=interval,
            timeout=timeout, headers_raw=headers_raw, body=body,
            verify_ssl=bool(v["verify_ssl"]), fail_threshold=threshold,
            retry_delay=retry, slow_ms=slow, sound=snd,
        )
        self.destroy()


# ---------------------------------------------------------------- histórico (janela)
class HistoryWindow(tk.Toplevel):
    def __init__(self, master, history: History):
        super().__init__(master)
        self.history = history
        self.title("Histórico de incidentes")
        self.configure(bg=C_BG)
        self.geometry("880x460")
        self.transient(master)

        top = tk.Frame(self, bg=C_BG)
        top.pack(fill="x", padx=16, pady=(14, 8))
        tk.Label(top, text="Histórico de incidentes", bg=C_BG, fg=C_TEXT,
                 font=("Segoe UI", 12, "bold")).pack(side="left")
        tk.Button(top, text="Exportar CSV", command=self._export, bg=C_PANEL_2, fg=C_TEXT,
                  relief="flat", padx=12, pady=5, font=("Segoe UI", 9),
                  activebackground=C_BORDER, cursor="hand2").pack(side="right")
        tk.Button(top, text="Atualizar", command=self._reload, bg=C_PANEL_2, fg=C_TEXT,
                  relief="flat", padx=12, pady=5, font=("Segoe UI", 9),
                  activebackground=C_BORDER, cursor="hand2").pack(side="right", padx=(0, 8))

        style = ttk.Style(self)
        style.configure("H.Treeview", background=C_PANEL, fieldbackground=C_PANEL,
                        foreground=C_TEXT, rowheight=26, borderwidth=0)
        style.configure("H.Treeview.Heading", background=C_PANEL_2, foreground=C_MUTED,
                        borderwidth=0, font=("Segoe UI", 9))
        style.map("H.Treeview", background=[("selected", C_ACCENT)])

        cols = ("ts", "event", "name", "detail", "dur")
        self.tree = ttk.Treeview(self, columns=cols, show="headings", style="H.Treeview")
        for c, txt, w in (("ts", "Quando", 150), ("event", "Evento", 110),
                          ("name", "Monitor", 160), ("detail", "Detalhe", 330),
                          ("dur", "Duração", 90)):
            self.tree.heading(c, text=txt)
            self.tree.column(c, width=w, anchor="w")
        self.tree.tag_configure("QUEDA", foreground=C_FAIL)
        self.tree.tag_configure("RECUPERACAO", foreground=C_OK)
        self.tree.tag_configure("LENTIDAO", foreground=C_WARN)
        self.tree.tag_configure("NORMALIZADO", foreground=C_OK)

        sb = ttk.Scrollbar(self, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True, padx=(16, 0), pady=(0, 16))
        sb.pack(side="right", fill="y", padx=(0, 16), pady=(0, 16))

        self.rows = []
        self._reload()

    def _reload(self):
        self.tree.delete(*self.tree.get_children())
        self.rows = self.history.read()
        if not self.rows:
            self.tree.insert("", "end", values=("—", "", "Nenhum incidente registrado", "", ""))
            return
        rotulos = {"QUEDA": "QUEDA", "RECUPERACAO": "RECUPERAÇÃO",
                   "LENTIDAO": "LENTIDÃO", "NORMALIZADO": "NORMALIZADO"}
        for r in self.rows:
            ts = r.get("ts", "").replace("T", "  ")
            ev = rotulos.get(r.get("event", ""), r.get("event", ""))
            dur = fmt_dur(r["duration_s"]) if r.get("duration_s") else "—"
            self.tree.insert("", "end", tags=(r.get("event", ""),),
                             values=(ts, ev, r.get("name", ""), r.get("detail", ""), dur))

    def _export(self):
        if not self.rows:
            messagebox.showinfo(APP_NAME, "Não há incidentes para exportar.", parent=self)
            return
        path = filedialog.asksaveasfilename(
            parent=self, defaultextension=".csv", filetypes=[("CSV", "*.csv")],
            initialfile=f"incidentes_{datetime.now():%Y-%m-%d}.csv")
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(["Quando", "Evento", "Monitor", "URL", "Detalhe", "Duração (s)"])
                for r in self.rows:
                    w.writerow([r.get("ts", ""), r.get("event", ""), r.get("name", ""),
                                r.get("url", ""), r.get("detail", ""), r.get("duration_s") or ""])
            messagebox.showinfo(APP_NAME, f"Exportado para:\n{path}", parent=self)
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Erro ao exportar:\n{e}", parent=self)


# ---------------------------------------------------------------- página de métricas
class MetricsPage(tk.Frame):
    """Visão analítica: compara os links entre si e ao longo do tempo."""

    def __init__(self, master, app):
        super().__init__(master, bg=C_BG)
        self.app = app

        # rolagem própria: no modo compacto os gráficos não cabem todos de uma vez
        self.cv = tk.Canvas(self, bg=C_BG, highlightthickness=0)
        sb = ttk.Scrollbar(self, orient="vertical", command=self.cv.yview)
        self.inner = tk.Frame(self.cv, bg=C_BG)
        self.inner.bind("<Configure>",
                        lambda e: self.cv.configure(scrollregion=self.cv.bbox("all")))
        # NÃO usar self._w aqui: é atributo interno do tkinter (caminho Tcl do widget)
        self._janela = self.cv.create_window((0, 0), window=self.inner, anchor="nw")
        self.cv.bind("<Configure>", lambda e: self.cv.itemconfig(self._janela, width=e.width))
        self.cv.configure(yscrollcommand=sb.set)
        self.cv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        top = tk.Frame(self.inner, bg=C_BG)
        top.pack(fill="x", pady=(4, 10))
        tk.Label(top, text="Métricas dos links", bg=C_BG, fg=C_TEXT,
                 font=("Segoe UI", 12, "bold")).pack(side="left")
        self.lbl_escopo = tk.Label(top, text="", bg=C_BG, fg=C_MUTED, font=("Segoe UI", 8))
        self.lbl_escopo.pack(side="left", padx=(10, 0))
        tk.Button(top, text="Exportar CSV", command=self._export, bg=C_PANEL_2, fg=C_TEXT,
                  relief="flat", padx=12, pady=4, font=("Segoe UI", 8),
                  activebackground=C_BORDER, cursor="hand2").pack(side="right")

        # ---- resumo
        self.resumo = tk.Frame(self.inner, bg=C_BG)
        self.resumo.pack(fill="x", pady=(0, 10))
        self.cards = {}
        for key, label in (("uptime", "UPTIME GERAL"), ("fora", "TEMPO TOTAL FORA"),
                           ("inc", "INCIDENTES"), ("pior", "MENOS ESTÁVEL")):
            b = tk.Frame(self.resumo, bg=C_PANEL, highlightthickness=1,
                         highlightbackground=C_BORDER)
            b.pack(side="left", fill="x", expand=True, padx=(0, 8))
            tk.Label(b, text=label, bg=C_PANEL, fg=C_MUTED,
                     font=("Segoe UI", 7)).pack(anchor="w", padx=10, pady=(8, 0))
            v = tk.Label(b, text="—", bg=C_PANEL, fg=C_TEXT, font=("Segoe UI", 13, "bold"))
            v.pack(anchor="w", padx=10, pady=(0, 8))
            self.cards[key] = v

        self.ch_uptime = BarChart(self.inner, "Uptime por monitor (acumulado)", height=170)
        self.ch_uptime.pack(fill="x", pady=(0, 8))

        self.ch_lat = LineChart(self.inner, "Latência ao longo do tempo (esta sessão)",
                                height=210)
        self.ch_lat.pack(fill="x", pady=(0, 8))

        self.ch_media = BarChart(self.inner, "Latência média por monitor (esta sessão)",
                                 height=170)
        self.ch_media.pack(fill="x", pady=(0, 8))

        self.ch_inc = StackedBarChart(self.inner, "Incidentes por monitor (histórico)",
                                      height=170)
        self.ch_inc.pack(fill="x", pady=(0, 8))

        # ---- tabela
        tk.Label(self.inner, text="COMPARATIVO", bg=C_BG, fg=C_MUTED,
                 font=("Segoe UI", 8)).pack(anchor="w", pady=(6, 4))
        style = ttk.Style(self)
        style.configure("M.Treeview", background=C_PANEL, fieldbackground=C_PANEL,
                        foreground=C_TEXT, rowheight=24, borderwidth=0)
        style.configure("M.Treeview.Heading", background=C_PANEL_2, foreground=C_MUTED,
                        borderwidth=0, font=("Segoe UI", 8))
        cols = ("nome", "status", "uptime", "media", "min", "max", "inc", "ultima")
        self.tree = ttk.Treeview(self.inner, columns=cols, show="headings",
                                 style="M.Treeview", height=6)
        for c, txt, wd in (("nome", "Monitor", 150), ("status", "Estado", 80),
                           ("uptime", "Uptime", 70), ("media", "Média", 70),
                           ("min", "Mín", 60), ("max", "Máx", 60),
                           ("inc", "Incid.", 55), ("ultima", "Última queda", 120)):
            self.tree.heading(c, text=txt)
            self.tree.column(c, width=wd, anchor="w")
        for st, cor in ((STATUS_ONLINE, C_OK), (STATUS_SLOW, C_WARN),
                        (STATUS_UNSTABLE, C_WARN), (STATUS_OFFLINE, C_FAIL),
                        (STATUS_PAUSED, C_IDLE)):
            self.tree.tag_configure(st, foreground=cor)
        self.tree.pack(fill="x", pady=(0, 14))

        self.linhas = []
        self.compacto = False

    def set_compact(self, c):
        """Em um quarto de tela os gráficos precisam encolher para continuarem legíveis."""
        if c == self.compacto:
            return
        self.compacto = c
        for card in self.cards.values():
            card.configure(font=("Segoe UI", 10 if c else 13, "bold"))
        for ch, alt_n, alt_c in ((self.ch_uptime, 170, 120), (self.ch_lat, 210, 150),
                                 (self.ch_media, 170, 120), (self.ch_inc, 170, 120)):
            ch.configure(height=alt_c if c else alt_n)
        self.tree.configure(height=4 if c else 6)
        self.cv.pack_configure(padx=0)

    # ---- cálculo
    def _stats(self, t: Target):
        lats = [s[1] for s in t.samples if s[2]]
        return {
            "media": int(sum(lats) / len(lats)) if lats else 0,
            "min": min(lats) if lats else 0,
            "max": max(lats) if lats else 0,
        }

    def refresh(self):
        app = self.app
        alvos = app.targets
        hist = app.history.read(limit=5000)

        quedas = {}
        lentos = {}
        ultima = {}
        fora_total = 0.0
        for r in hist:
            n = r.get("name", "")
            ev = r.get("event")
            if ev == "QUEDA":
                quedas[n] = quedas.get(n, 0) + 1
                ultima[n] = r.get("ts", "").replace("T", " ")[5:]
            elif ev == "LENTIDAO":
                lentos[n] = lentos.get(n, 0) + 1
            elif ev == "RECUPERACAO":
                fora_total += r.get("duration_s") or 0

        # resumo
        checks = sum(t.checks for t in alvos)
        oks = sum(t.oks for t in alvos)
        self.cards["uptime"].configure(
            text=f"{oks / checks * 100:.2f}%" if checks else "—",
            fg=cor_uptime(oks / checks * 100) if checks else C_TEXT)
        self.cards["fora"].configure(text=fmt_dur(fora_total) if fora_total else "0s",
                                     fg=C_FAIL if fora_total else C_TEXT)
        tot_inc = sum(quedas.values()) + sum(lentos.values())
        self.cards["inc"].configure(text=str(tot_inc), fg=C_WARN if tot_inc else C_TEXT)

        piores = [t for t in alvos if t.checks]
        if piores:
            pior = min(piores, key=lambda t: t.uptime)
            nome = pior.name if pior.uptime < 100 else "—"
            self.cards["pior"].configure(
                text=(nome[:14] if nome != "—" else "todos OK"),
                fg=C_FAIL if nome != "—" else C_OK)
        else:
            self.cards["pior"].configure(text="—", fg=C_TEXT)

        amostras = sum(len(t.samples) for t in alvos)
        self.lbl_escopo.configure(
            text=f"· {len(alvos)} monitores · {checks} verificações · {amostras} amostras na sessão")

        # uptime por monitor
        self.ch_uptime.set_data([
            (t.name, max(t.uptime, 0.5), cor_uptime(t.uptime), f"{t.uptime:.2f}%")
            for t in sorted(alvos, key=lambda x: x.uptime) if t.checks])

        # latência no tempo
        self.ch_lat.set_data([(t.name, cor_serie(i), list(t.samples))
                              for i, t in enumerate(alvos) if t.samples])

        # latência média
        med = []
        for i, t in enumerate(alvos):
            s = self._stats(t)
            if s["media"]:
                cor = C_WARN if (t.slow_ms and s["media"] > t.slow_ms) else cor_serie(i)
                med.append((t.name, s["media"], cor, f"{s['media']} ms"))
        self.ch_media.set_data(sorted(med, key=lambda x: -x[1]))

        # incidentes
        inc = [(t.name, quedas.get(t.name, 0), lentos.get(t.name, 0)) for t in alvos]
        inc = [x for x in inc if x[1] or x[2]]
        self.ch_inc.set_data(sorted(inc, key=lambda x: -(x[1] + x[2])))

        # tabela
        self.tree.delete(*self.tree.get_children())
        self.linhas = []
        for t in alvos:
            s = self._stats(t)
            linha = (t.name, t.status, f"{t.uptime:.2f}%" if t.checks else "—",
                     f"{s['media']} ms" if s["media"] else "—",
                     f"{s['min']} ms" if s["min"] else "—",
                     f"{s['max']} ms" if s["max"] else "—",
                     str(quedas.get(t.name, 0) + lentos.get(t.name, 0)),
                     ultima.get(t.name, "—"))
            self.tree.insert("", "end", values=linha, tags=(t.status,))
            self.linhas.append(linha)
        self.tree.configure(height=max(3, min(10, len(alvos) or 3)))

    def _export(self):
        if not self.linhas:
            messagebox.showinfo(APP_NAME, "Não há métricas para exportar.", parent=self)
            return
        path = filedialog.asksaveasfilename(
            parent=self, defaultextension=".csv", filetypes=[("CSV", "*.csv")],
            initialfile=f"metricas_{datetime.now():%Y-%m-%d_%H%M}.csv")
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(["Monitor", "Estado", "Uptime", "Latência média", "Mínima",
                            "Máxima", "Incidentes", "Última queda"])
                w.writerows(self.linhas)
            messagebox.showinfo(APP_NAME, f"Exportado para:\n{path}", parent=self)
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Erro ao exportar:\n{e}", parent=self)


# ---------------------------------------------------------------- app
class App(tk.Tk):
    _AUDIO_MUDO = ("⚠  Áudio indisponível nesta máquina — o alarme sonoro NÃO vai tocar. "
                   "O alerta visual continua funcionando.")
    PAD = 16
    # abaixo disso a interface muda para o modo compacto (um quarto de 1920x1080 = 960x540)
    COMPACT_W = 980
    COMPACT_H = 620

    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} v{APP_VERSION}")
        self.geometry("1040x700")
        self.minsize(360, 300)          # cabe em um quarto de tela, ou menos
        self.configure(bg=C_BG)
        self.compacto = False
        self._kpi_cols = 0
        self._set_icon()

        self.targets: list[Target] = []
        self.cards: dict[int, TargetCard] = {}
        self.results = queue.Queue()
        self.history = History()
        self.alarm = Alarm()
        self.default_sound = ""        # "" = bipe embutido
        self.warn_sound = ""           # som do aviso amarelo; "" = toque embutido
        self.warn_enabled = True       # tocar som no amarelo?
        self.warn_alert_enabled = True # ligar/desligar o alerta amarelo por completo
        self.warn_banner_enabled = True
        self.warn_on_unstable = True   # instável também conta como amarelo?
        self.default_slow_ms = 2000    # limite de lentidão para monitores novos
        self.warn_cooldown = 60        # segundos entre toques do mesmo monitor
        self.topmost = False
        self.remember_geometry = True
        self.saved_geometry = ""
        self.auto_start = True         # retoma o monitoramento sozinho ao abrir
        self._erro_config = ""
        self.monitoring = False
        self.alarm_muted = False
        self.acked: set[int] = set()        # quedas reconhecidas (vermelho)
        self.acked_warn: set[int] = set()   # avisos dispensados (amarelo)
        self._warn_chimed: dict[int, float] = {}   # trava anti-repetição do toque
        self._flash_on = False
        self._stop_evt = threading.Event()

        self._afters: list[str] = []
        self._closing = False

        self._build_ui()
        self._load()
        if self.remember_geometry and self.saved_geometry:
            try:
                self.geometry(self.saved_geometry)
            except tk.TclError:
                pass
        self.attributes("-topmost", self.topmost)
        self.bind("<Configure>", self._on_resize)
        self.update_idletasks()
        self._layout_kpis(self.winfo_width())
        self.compacto = not (self.winfo_width() < self.COMPACT_W)   # força o 1º apply
        self._on_resize_manual()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._later(150, self._drain)
        self._later(400, self._flash_tick)
        self._later(1000, self._tick_durations)
        self._later(600, self._audio_selftest)
        self._later(2000, self._watch_sound_errors)
        # se o programa mudou de pasta, conserta a entrada do logon sozinho
        try:
            startup_sync()
        except Exception:
            pass
        if self._erro_config:
            self.lbl_status_bar.configure(text="⚠  " + self._erro_config, fg=C_WARN)
        # a máquina do plantão pode reiniciar sozinha: retoma sem depender de alguém clicar
        if self.auto_start and self.targets:
            self._later(800, self._start_monitor)

    def _later(self, ms, fn):
        """after() rastreado: permite cancelar tudo no fechamento, para que nenhum
        callback dispare sobre uma janela já destruída."""
        if self._closing:
            return
        self._afters.append(self.after(ms, fn))
        if len(self._afters) > 200:
            self._afters = self._afters[-50:]

    # ---------------- UI
    def _build_ui(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TCombobox", fieldbackground=C_PANEL_2, background=C_PANEL_2,
                        foreground=C_TEXT, arrowcolor=C_TEXT, borderwidth=0)
        style.configure("TNotebook", background=C_BG, borderwidth=0)
        style.configure("TNotebook.Tab", background=C_PANEL, foreground=C_MUTED,
                        padding=(14, 7), borderwidth=0)
        style.map("TNotebook.Tab", background=[("selected", C_PANEL_2)],
                  foreground=[("selected", C_TEXT)])

        # ---- header
        self.header = tk.Frame(self, bg=C_PANEL, height=64)
        self.header.pack(fill="x")
        self.header.pack_propagate(False)

        left = tk.Frame(self.header, bg=C_PANEL)
        left.pack(side="left", padx=12)
        tk.Label(left, text="GTI", bg=C_ACCENT, fg="white", font=("Segoe UI", 11, "bold"),
                 padx=7, pady=2).pack(side="left")
        self.lbl_titulo = tk.Label(left, text="  Links Monitor", bg=C_PANEL, fg=C_TEXT,
                                   font=("Segoe UI", 14, "bold"))
        self.lbl_titulo.pack(side="left")

        right = tk.Frame(self.header, bg=C_PANEL)
        right.pack(side="right", padx=12)
        self.btns = []

        def hbtn(longo, curto, cmd, bg=C_PANEL_2, fg=C_TEXT, bold=False):
            b = tk.Button(right, text=longo, command=cmd, bg=bg, fg=fg, relief="flat",
                          padx=14, pady=7, cursor="hand2",
                          font=("Segoe UI", 9, "bold" if bold else "normal"),
                          activebackground=C_BORDER)
            b.pack(side="right", padx=(10, 0))
            self.btns.append((b, longo, curto))
            return b

        self.btn_start = hbtn("▶  Iniciar monitoramento", "▶", self._toggle_monitor,
                              C_OK, "white", True)
        self.btn_start.configure(activebackground="#1aa34a")
        self.btn_add = hbtn("+  Novo monitor", "+", self._add)
        self.btn_hist = hbtn("Histórico", "🕐", self._open_history)
        self.btn_cfg = hbtn("⚙ Configurações", "⚙", self._open_settings)
        self.btn_sound = hbtn("♪ Som", "♪", self._open_sound_settings)
        self.btn_mute = hbtn("🔊 Alarme: ON", "🔊", self._toggle_mute)

        # ---- área de alertas (ordem fixa: vermelho, amarelo, aviso de áudio)
        self.alerts = tk.Frame(self, bg=C_BG)
        self.alerts.pack(fill="x")

        # banner vermelho — queda confirmada
        self.banner = tk.Frame(self.alerts, bg=C_FAIL, height=46)
        self.banner.pack_propagate(False)
        inner = tk.Frame(self.banner, bg=C_FAIL)
        inner.pack(fill="both", expand=True, padx=20)
        self.banner_lbl = tk.Label(inner, text="", bg=C_FAIL, fg="white",
                                   font=("Segoe UI", 10, "bold"))
        self.banner_lbl.pack(side="left", pady=12)
        self.btn_ack = tk.Button(inner, text="Reconhecer alarme", command=self._ack,
                                 bg="#ffffff", fg=C_FAIL, relief="flat", padx=12, pady=4,
                                 font=("Segoe UI", 8, "bold"), cursor="hand2",
                                 activebackground="#f1f5f9")
        self.btn_ack.pack(side="right", pady=10)

        # banner amarelo — lentidão / instabilidade (não pisca: gravidade menor)
        self.warn_banner = tk.Frame(self.alerts, bg=C_WARN, height=40)
        self.warn_banner.pack_propagate(False)
        winner = tk.Frame(self.warn_banner, bg=C_WARN)
        winner.pack(fill="both", expand=True, padx=20)
        self.warn_lbl = tk.Label(winner, text="", bg=C_WARN, fg="#3b2600",
                                 font=("Segoe UI", 9, "bold"))
        self.warn_lbl.pack(side="left", pady=10)
        self.btn_ack_warn = tk.Button(winner, text="Dispensar aviso", command=self._ack_warn,
                                      bg="#3b2600", fg=C_WARN, relief="flat", padx=12, pady=3,
                                      font=("Segoe UI", 8, "bold"), cursor="hand2",
                                      activebackground="#5c3d00")
        self.btn_ack_warn.pack(side="right", pady=9)

        # ---- aviso de áudio
        self.audio_warn = tk.Frame(self.alerts, bg=C_WARN, height=28)
        self.audio_warn.pack_propagate(False)
        self.audio_warn_lbl = tk.Label(self.audio_warn, text=self._AUDIO_MUDO, bg=C_WARN,
                                       fg="#3b2600", font=("Segoe UI", 8, "bold"))
        self.audio_warn_lbl.pack(pady=5)
        self._audio_warn_on = False

        # ---- abas: Monitores | Métricas
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=self.PAD, pady=(8, 0))
        self.page_mon = tk.Frame(self.nb, bg=C_BG)
        self.nb.add(self.page_mon, text="  Monitores  ")
        self.page_met = MetricsPage(self.nb, self)
        self.nb.add(self.page_met, text="  Métricas  ")
        self.nb.bind("<<NotebookTabChanged>>", lambda e: self._on_tab())

        # ---- KPIs (grid: reflui para 2 linhas no modo compacto)
        self.kpi_row = tk.Frame(self.page_mon, bg=C_BG)
        self.kpi_row.pack(fill="x", pady=(10, 8))
        self.kpis = {}
        self.kpi_boxes = []
        self.kpi_labels = []
        for key, label, curto in (("total", "MONITORES", "MON"), ("online", "ONLINE", "ON"),
                                  ("warn", "ATENÇÃO", "ATEN"), ("offline", "FORA DO AR", "FORA"),
                                  ("avg", "LATÊNCIA MÉDIA", "LATÊNCIA"),
                                  ("uptime", "UPTIME GERAL", "UPTIME")):
            box = tk.Frame(self.kpi_row, bg=C_PANEL, highlightthickness=1,
                           highlightbackground=C_BORDER)
            lbl = tk.Label(box, text=label, bg=C_PANEL, fg=C_MUTED, font=("Segoe UI", 8))
            lbl.pack(anchor="w", padx=14, pady=(10, 0))
            v = tk.Label(box, text="0", bg=C_PANEL, fg=C_TEXT, font=("Segoe UI", 19, "bold"))
            v.pack(anchor="w", padx=14, pady=(0, 10))
            self.kpis[key] = v
            self.kpi_boxes.append(box)
            self.kpi_labels.append((lbl, label, curto))

        # ---- lista
        wrap = tk.Frame(self.page_mon, bg=C_BG)
        wrap.pack(fill="both", expand=True, pady=(4, 0))
        self.canvas = tk.Canvas(wrap, bg=C_BG, highlightthickness=0)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.canvas.yview)
        self.list_frame = tk.Frame(self.canvas, bg=C_BG)
        self.list_frame.bind("<Configure>",
                             lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self._win = self.canvas.create_window((0, 0), window=self.list_frame, anchor="nw")
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfig(self._win, width=e.width))
        self.canvas.configure(yscrollcommand=sb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.canvas.bind_all("<MouseWheel>",
                             lambda e: self.canvas.yview_scroll(int(-e.delta / 120), "units"))

        self.empty = tk.Label(self.list_frame,
                              text="Nenhum monitor cadastrado.\nClique em “+ Novo monitor” para começar.",
                              bg=C_BG, fg=C_MUTED, font=("Segoe UI", 10), justify="center")

        # ---- status bar
        self.status_bar = tk.Frame(self, bg=C_PANEL, height=28)
        self.status_bar.pack(fill="x", side="bottom")
        self.status_bar.pack_propagate(False)
        self.lbl_status_bar = tk.Label(self.status_bar, text="Parado", bg=C_PANEL, fg=C_MUTED,
                                       font=("Segoe UI", 8))
        self.lbl_status_bar.pack(side="left", padx=20)
        self.lbl_versao = tk.Label(self.status_bar, text=f"{APP_NAME} v{APP_VERSION}",
                                   bg=C_PANEL, fg=C_MUTED, font=("Segoe UI", 8))
        self.lbl_versao.pack(side="right", padx=20)

    def _set_icon(self):
        """Ícone da janela. Empacotado, o .ico vem de dentro do próprio .exe."""
        raiz = getattr(sys, "_MEIPASS", BASE_DIR)   # _MEIPASS = pasta interna do PyInstaller
        for p in (os.path.join(raiz, "icone.ico"), os.path.join(BASE_DIR, "icone.ico")):
            if os.path.exists(p):
                try:
                    self.iconbitmap(p)
                    return
                except tk.TclError:
                    pass

    # ---------------- densidade / modo compacto
    def _on_resize_manual(self):
        self.compacto = (self.winfo_width() < self.COMPACT_W
                         or self.winfo_height() < self.COMPACT_H)
        self._apply_density()

    def _on_resize(self, ev):
        if ev.widget is not self:
            return
        compacto = ev.width < self.COMPACT_W or ev.height < self.COMPACT_H
        if compacto != self.compacto:
            self.compacto = compacto
            self._apply_density()
        self._layout_kpis(ev.width)

    def _layout_kpis(self, largura):
        """Seis KPIs lado a lado só cabem em janela larga; senão, reflui para 3x2."""
        cols = 6 if largura >= 900 else (3 if largura >= 420 else 2)
        if cols == self._kpi_cols:
            return
        self._kpi_cols = cols
        for b in self.kpi_boxes:
            b.grid_forget()
        for i, b in enumerate(self.kpi_boxes):
            b.grid(row=i // cols, column=i % cols, sticky="nsew",
                   padx=(0, 6), pady=(0, 6))
        for c in range(cols):
            self.kpi_row.columnconfigure(c, weight=1, uniform="kpi")
        for c in range(cols, 6):
            self.kpi_row.columnconfigure(c, weight=0, uniform="")

    def _apply_density(self):
        """Ajusta fontes, rótulos e espaçamentos para caber em um quarto de tela."""
        c = self.compacto
        # KPIs
        for (lbl, longo, curto) in self.kpi_labels:
            lbl.configure(text=curto if c else longo, font=("Segoe UI", 7 if c else 8))
            lbl.pack_configure(padx=8 if c else 14, pady=(6, 0) if c else (10, 0))
        for v in self.kpis.values():
            v.configure(font=("Segoe UI", 13 if c else 19, "bold"))
            v.pack_configure(padx=8 if c else 14, pady=(0, 6) if c else (0, 10))

        # cabeçalho
        self.header.configure(height=44 if c else 64)
        self.lbl_titulo.configure(text="  Monitor" if c else "  Links Monitor",
                                  font=("Segoe UI", 11 if c else 14, "bold"))
        for btn, longo, curto in self.btns:
            btn.configure(text=curto if c else longo,
                          padx=7 if c else 14, pady=4 if c else 7,
                          font=("Segoe UI", 8 if c else 9,
                                "bold" if btn is self.btn_start else "normal"))
            btn.pack_configure(padx=(4, 0) if c else (10, 0))
        self._sync_sound_btn()
        self._sync_mute_btn()

        # banners
        self.banner.configure(height=38 if c else 46)
        self.banner_lbl.configure(font=("Segoe UI", 8 if c else 10, "bold"))
        self.warn_banner.configure(height=34 if c else 40)
        self.warn_lbl.configure(font=("Segoe UI", 8 if c else 9, "bold"))
        self.btn_ack.configure(text="OK" if c else "Reconhecer alarme")
        self.btn_ack_warn.configure(text="OK" if c else "Dispensar aviso")
        self.audio_warn_lbl.configure(font=("Segoe UI", 7 if c else 8, "bold"))

        pad = 8 if c else self.PAD
        self.nb.pack_configure(padx=pad)
        self.status_bar.configure(height=22 if c else 28)
        self.lbl_status_bar.pack_configure(padx=8 if c else 20)
        self.lbl_versao.pack_configure(padx=8 if c else 20)
        self.lbl_versao.configure(text=f"v{APP_VERSION}" if c else f"{APP_NAME} v{APP_VERSION}")

        for card in self.cards.values():
            card.set_compact(c)
        self.page_met.set_compact(c)

    def _snap(self, canto):
        """Encaixa a janela em um quarto de tela, no canto escolhido."""
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = sw // 2, sh // 2
        x = 0 if "esq" in canto else sw - w
        y = 0 if "cima" in canto else sh - h - 40   # desconta a barra de tarefas
        self.geometry(f"{w}x{h}+{x}+{max(y, 0)}")
        self.update_idletasks()

    def _toggle_topmost(self):
        self.topmost = not self.topmost
        self.attributes("-topmost", self.topmost)
        self._save()

    def _audio_selftest(self):
        threading.Thread(target=self._audio_selftest_bg, daemon=True).start()

    def _audio_selftest_bg(self):
        ok = self.alarm.selftest()
        # a janela pode ter sido fechada enquanto o teste rodava
        try:
            if self.winfo_exists():
                self.after(0, lambda: self._show_audio_warn(not ok))
        except (RuntimeError, tk.TclError):
            pass

    def _layout_alerts(self, red=False, yellow=False):
        """Reempacota os alertas em ordem fixa de gravidade: vermelho, amarelo, áudio."""
        for w in (self.banner, self.warn_banner, self.audio_warn):
            w.pack_forget()
        if red:
            self.banner.pack(fill="x")
        if yellow:
            self.warn_banner.pack(fill="x")
        if self._audio_warn_on:
            self.audio_warn.pack(fill="x")

    def _show_audio_warn(self, show, text=None):
        if not self.winfo_exists():
            return
        if show:
            self.audio_warn_lbl.configure(text=text or self._AUDIO_MUDO)
        self._audio_warn_on = bool(show)
        self._evaluate_alarm()

    def _watch_sound_errors(self):
        """Se o arquivo escolhido falhar durante um alarme real, avisa que o bipe assumiu."""
        err = self.alarm.file_error
        if err:
            self._show_audio_warn(
                True,
                f"⚠  Não foi possível tocar “{os.path.basename(err)}” — o bipe padrão "
                f"está sendo usado no lugar. Verifique o arquivo em ♪ Som.")
        elif self.alarm.audio_ok is False:
            self._show_audio_warn(True, self._AUDIO_MUDO)
        elif self.audio_warn.winfo_ismapped():
            self._show_audio_warn(False)
        self._later(2000, self._watch_sound_errors)

    # ---------------- persistência
    def _load(self):
        if os.path.exists(CONFIG_FILE):
            try:
                # utf-8-sig: o Bloco de Notas e o PowerShell gravam com BOM, e o
                # utf-8 puro engasga nele. Aceita os dois formatos.
                with open(CONFIG_FILE, encoding="utf-8-sig") as f:
                    data = json.load(f)
                # v1 era uma lista pura; v2 é um dicionário com config + monitores
                if isinstance(data, dict):
                    cfg = data.get("config", {})
                    self.default_sound = cfg.get("default_sound", "")
                    self.warn_sound = cfg.get("warn_sound", "")
                    self.warn_enabled = cfg.get("warn_enabled", True)
                    self.warn_alert_enabled = cfg.get("warn_alert_enabled", True)
                    self.warn_banner_enabled = cfg.get("warn_banner_enabled", True)
                    self.warn_on_unstable = cfg.get("warn_on_unstable", True)
                    self.default_slow_ms = cfg.get("default_slow_ms", 2000)
                    self.warn_cooldown = cfg.get("warn_cooldown", 60)
                    self.topmost = cfg.get("topmost", False)
                    self.remember_geometry = cfg.get("remember_geometry", True)
                    self.saved_geometry = cfg.get("geometry", "")
                    self.auto_start = cfg.get("auto_start", True)
                    itens = data.get("monitores", [])
                else:
                    itens = data
                self.targets = [Target(**{k: v for k, v in d.items() if k in PERSIST})
                                for d in itens]
            except Exception as e:
                # Nada de diálogo modal aqui: ele bloqueia a abertura e, numa máquina
                # de plantão sem ninguém por perto, o monitoramento nunca começa.
                # Preserva o arquivo problemático e avisa na barra de status.
                ruim = CONFIG_FILE + ".invalido"
                try:
                    shutil.copy2(CONFIG_FILE, ruim)
                except Exception:
                    ruim = CONFIG_FILE
                self._erro_config = (f"Configuração ilegível ({type(e).__name__}) — "
                                     f"cópia preservada em {os.path.basename(ruim)}")
                self.targets = []
        self._sync_sound_btn()
        for t in self.targets:
            if not t.enabled:
                t.status = STATUS_PAUSED
                t.detail = "Monitor pausado"
        self._rebuild()

    def _save(self):
        try:
            data = {
                "versao": 2,
                "config": {"default_sound": self.default_sound,
                           "warn_sound": self.warn_sound,
                           "warn_enabled": self.warn_enabled,
                           "warn_alert_enabled": self.warn_alert_enabled,
                           "warn_banner_enabled": self.warn_banner_enabled,
                           "warn_on_unstable": self.warn_on_unstable,
                           "default_slow_ms": self.default_slow_ms,
                           "warn_cooldown": self.warn_cooldown,
                           "topmost": self.topmost,
                           "remember_geometry": self.remember_geometry,
                           "auto_start": self.auto_start,
                           "geometry": self._geom()},
                "monitores": [t.to_dict() for t in self.targets],
            }
            tmp = CONFIG_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            os.replace(tmp, CONFIG_FILE)  # escrita atômica: nunca deixa o arquivo pela metade
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Erro ao salvar:\n{e}")

    # ---------------- CRUD
    def _rebuild(self):
        for c in self.cards.values():
            c.destroy()
        self.cards.clear()
        self.empty.pack_forget()
        if not self.targets:
            self.empty.pack(pady=70)
        for t in self.targets:
            card = TargetCard(self.list_frame, t, self._edit, self._delete,
                              self._toggle_target, self._check_now)
            card.pack(fill="x", pady=(0, 8))
            card.set_compact(self.compacto)
            self.cards[id(t)] = card
        self._update_kpis()

    def _add(self):
        dlg = TargetDialog(self, None, self.alarm, self.default_sound,
                           self.default_slow_ms)
        if dlg.result:
            self.targets.append(dlg.result)
            self._save()
            self._rebuild()
            if self.monitoring:
                self._check_now(dlg.result)

    def _edit(self, t: Target):
        dlg = TargetDialog(self, t, self.alarm, self.default_sound)
        if dlg.result:
            for f in PERSIST:
                if f not in ("checks", "oks"):
                    setattr(t, f, getattr(dlg.result, f))
            t._next_run = 0
            self._save()
            self._rebuild()

    def _delete(self, t: Target):
        if not messagebox.askyesno(APP_NAME, f"Remover o monitor “{t.name}”?"):
            return
        # remoção por identidade — nunca apaga um homônimo por engano
        self.targets = [x for x in self.targets if x is not t]
        self.acked.discard(id(t))
        self.acked_warn.discard(id(t))
        self._warn_chimed.pop(id(t), None)
        self._save()
        self._rebuild()
        self._evaluate_alarm()

    def _toggle_target(self, t: Target):
        t.enabled = not t.enabled
        t.status = STATUS_UNKNOWN if t.enabled else STATUS_PAUSED
        t.detail = "Aguardando verificação" if t.enabled else "Monitor pausado"
        t.fails = 0
        t.down_since = 0
        t._next_run = 0
        self.acked.discard(id(t))
        self.acked_warn.discard(id(t))
        self._warn_chimed.pop(id(t), None)
        self._save()
        self.cards[id(t)].refresh()
        self._evaluate_alarm()
        self._update_kpis()

    def _toggle_mute(self):
        self.alarm_muted = not self.alarm_muted
        self.alarm.enabled = not self.alarm_muted
        self._sync_mute_btn()

    def _sync_mute_btn(self):
        if self.compacto:
            txt = "🔇" if self.alarm_muted else "🔊"
        else:
            txt = "🔇 Alarme: OFF" if self.alarm_muted else "🔊 Alarme: ON"
        self.btn_mute.configure(text=txt, fg=C_MUTED if self.alarm_muted else C_TEXT)

    def _ack(self):
        """Reconhece os incidentes atuais: silencia o alarme sem desarmar futuros."""
        for t in self._down_targets():
            self.acked.add(id(t))
        self._evaluate_alarm()

    def _ack_warn(self):
        """Dispensa os avisos amarelos atuais. Some da tela, mas o card segue amarelo
        e um monitor novo entrando em lentidão reexibe o banner."""
        for t in self._warn_targets():
            self.acked_warn.add(id(t))
        self._evaluate_alarm()

    def _open_history(self):
        HistoryWindow(self, self.history)

    def _geom(self):
        try:
            return self.geometry() if self.remember_geometry else ""
        except tk.TclError:
            return ""

    def _open_settings(self):
        cfg = {k: getattr(self, k) for k in
               ("warn_alert_enabled", "warn_banner_enabled", "warn_on_unstable",
                "warn_enabled", "default_slow_ms", "warn_cooldown", "topmost",
                "remember_geometry", "auto_start")}
        dlg = SettingsDialog(self, cfg)
        if dlg.result:
            for k, v in dlg.result.items():
                setattr(self, k, v)
            self.attributes("-topmost", self.topmost)
            self._save()
            self._rebuild()
            self._update_kpis()
            self._evaluate_alarm()

    def _on_tab(self):
        """Recalcula as métricas ao abrir a aba — não faz sentido computar em segundo plano."""
        try:
            if self.nb.index(self.nb.select()) == 1:
                self.page_met.refresh()
        except (tk.TclError, AttributeError):
            pass

    # ---------------- som
    def resolve_sound(self, t: Target):
        """Som do monitor, com o padrão global como reserva. '' = bipe embutido."""
        return (t.sound or "").strip() or self.default_sound

    def _open_sound_settings(self):
        dlg = SoundSettingsDialog(self, self.alarm, self.default_sound,
                                  self.warn_sound, self.warn_enabled)
        if dlg.result is not None:
            self.default_sound = dlg.result["default_sound"]
            self.warn_sound = dlg.result["warn_sound"]
            self.warn_enabled = dlg.result["warn_enabled"]
            self.alarm.file_error = None
            self._sync_sound_btn()
            self._save()
            self._rebuild()          # atualiza o rótulo "usando padrão" nos cards
            self._evaluate_alarm()

    def _sync_sound_btn(self):
        if not hasattr(self, "btn_sound"):
            return
        if self.compacto:
            txt = "♪"
        elif self.default_sound:
            nome = os.path.basename(self.default_sound)
            txt = f"♪ {nome[:12]}{'…' if len(nome) > 12 else ''}"
        else:
            txt = "♪ Som"
        self.btn_sound.configure(text=txt)

    # ---------------- monitoramento
    def _toggle_monitor(self):
        self._stop_monitor() if self.monitoring else self._start_monitor()

    def _start_monitor(self):
        if not self.targets:
            messagebox.showinfo(APP_NAME, "Cadastre ao menos um monitor antes de iniciar.")
            return
        self.monitoring = True
        self._stop_evt.clear()
        for t in self.targets:
            t._next_run = 0
        threading.Thread(target=self._scheduler, daemon=True).start()
        self.btn_start.configure(text="■  Parar monitoramento", bg=C_FAIL,
                                 activebackground="#c53030")
        self.lbl_status_bar.configure(text="Monitorando…", fg=C_OK)

    def _stop_monitor(self):
        self.monitoring = False
        self._stop_evt.set()
        self.alarm.stop()
        self._set_flash(False)
        self.acked.clear()
        self.acked_warn.clear()
        self._warn_chimed.clear()
        for t in self.targets:
            if t.enabled:
                t.status = STATUS_UNKNOWN
                t.detail = "Monitoramento parado"
                t.fails = 0
                t.down_since = 0
            card = self.cards.get(id(t))
            if card:
                card.refresh()
        self.btn_start.configure(text="▶  Iniciar monitoramento", bg=C_OK,
                                 activebackground="#1aa34a")
        self.lbl_status_bar.configure(text="Parado", fg=C_MUTED)
        self._layout_alerts(red=False, yellow=False)
        self._save()
        self._update_kpis()

    def _scheduler(self):
        """Dispara as checagens conforme o intervalo (ou o retry curto) de cada alvo."""
        while not self._stop_evt.is_set():
            now = time.time()
            for t in list(self.targets):
                if not t.enabled or now < t._next_run:
                    continue
                t._next_run = now + t.interval
                threading.Thread(target=self._run_check, args=(t,), daemon=True).start()
            self._stop_evt.wait(0.5)

    def _run_check(self, t: Target):
        self.results.put((t, STATUS_CHECKING, "Verificando…", t.latency_ms))
        ok, detail, latency = check_target(t)
        self.results.put((t, STATUS_ONLINE if ok else STATUS_OFFLINE, detail, latency))

    def _check_now(self, t: Target):
        threading.Thread(target=self._run_check, args=(t,), daemon=True).start()

    def _notify_warn(self, t: Target):
        """Toque único ao entrar no amarelo, com trava de 60s por monitor para que um
        link oscilante não vire uma sequência de toques."""
        if not (self.warn_alert_enabled and self.warn_enabled and self.monitoring):
            return
        if t.status == STATUS_UNSTABLE and not self.warn_on_unstable:
            return
        agora = time.time()
        if agora - self._warn_chimed.get(id(t), 0) < self.warn_cooldown:
            return
        self._warn_chimed[id(t)] = agora
        self.alarm.chime(self.warn_sound)

    def _apply(self, t: Target, status, detail, latency):
        """Aplica um resultado e decide entre INSTÁVEL (suspeita) e OFFLINE (confirmado)."""
        t.latency_ms = latency
        if status == STATUS_CHECKING:
            # não sobrescreve um estado confirmado com "verificando"
            if t.status in (STATUS_UNKNOWN, STATUS_PAUSED):
                t.status, t.detail = status, detail
            return
        antes = t.status
        t.last_check = datetime.now().strftime("%H:%M:%S")
        t.checks += 1
        t.samples.append((time.time(), latency, status == STATUS_ONLINE))

        if status == STATUS_ONLINE:
            t.oks += 1
            was_down = t.status == STATUS_OFFLINE
            t.fails = 0
            if was_down:
                dur = time.time() - t.down_since if t.down_since else None
                self.history.log("RECUPERACAO", t, detail, dur)
                t.detail = f"Recuperado após {fmt_dur(dur)} — {detail}" if dur else detail
            else:
                t.detail = detail
            t.down_since = 0
            self.acked.discard(id(t))
            t.status = STATUS_SLOW if (t.slow_ms and latency > t.slow_ms) else STATUS_ONLINE

            if t.status == STATUS_SLOW:
                t.detail = f"Resposta lenta: {latency} ms (limite {t.slow_ms} ms) — {detail}"
                if antes != STATUS_SLOW:                 # entrou no amarelo agora
                    self.history.log("LENTIDAO", t, f"{latency} ms (limite {t.slow_ms} ms)")
                    self._notify_warn(t)
            elif antes == STATUS_SLOW:                   # saiu do amarelo
                self.history.log("NORMALIZADO", t, f"{latency} ms — voltou ao normal")
                self._warn_chimed.pop(id(t), None)
            return

        # falhou
        t.fails += 1
        if t.fails < t.fail_threshold:
            t.status = STATUS_UNSTABLE
            t.detail = f"Falha {t.fails}/{t.fail_threshold} — confirmando em {t.retry_delay}s: {detail}"
            t._next_run = time.time() + t.retry_delay   # recheca rápido em vez do intervalo cheio
            if antes != STATUS_UNSTABLE:
                self._notify_warn(t)
            return

        if t.status != STATUS_OFFLINE:
            t.down_since = time.time()
            self.history.log("QUEDA", t, detail)
            flash_taskbar(self)
        t.status = STATUS_OFFLINE
        t.detail = detail
        self._warn_chimed.pop(id(t), None)

    def _drain(self):
        changed = False
        while True:
            try:
                t, status, detail, latency = self.results.get_nowait()
            except queue.Empty:
                break
            if not any(x is t for x in self.targets) or not t.enabled:
                continue
            self._apply(t, status, detail, latency)
            card = self.cards.get(id(t))
            if card:
                card.refresh()
            changed = True

        if changed:
            self._update_kpis()
            self._evaluate_alarm()
        self._later(150, self._drain)

    def _tick_durations(self):
        """Mantém o contador de 'fora há X' vivo entre as checagens."""
        if self.monitoring:
            for t in self._down_targets():
                card = self.cards.get(id(t))
                if card:
                    card.refresh()
        self._met_tick = getattr(self, "_met_tick", 0) + 1
        if self._met_tick % 5 == 0:      # métricas a cada 5s, só com a aba aberta
            self._on_tab()
        self._later(1000, self._tick_durations)

    def _down_targets(self):
        return [t for t in self.targets if t.enabled and t.status == STATUS_OFFLINE]

    def _warn_targets(self):
        """Monitores em estado amarelo, conforme o que estiver configurado."""
        if not self.warn_alert_enabled:
            return []
        estados = [STATUS_SLOW] + ([STATUS_UNSTABLE] if self.warn_on_unstable else [])
        return [t for t in self.targets if t.enabled and t.status in estados]

    def _warn_text(self, t: Target):
        if t.status == STATUS_SLOW:
            return f"{t.name} (lento: {t.latency_ms} ms)"
        return f"{t.name} (instável: {t.fails}/{t.fail_threshold})"

    def _evaluate_alarm(self):
        down = self._down_targets()
        unacked = [t for t in down if id(t) not in self.acked]
        red = bool(down and self.monitoring)

        if red:
            if unacked:
                # toca o som do primeiro monitor não reconhecido que caiu
                self.alarm.sound_path = self.resolve_sound(unacked[0])
                self.alarm.start()
            else:
                self.alarm.stop()
            names = ", ".join(t.name for t in down[:4])
            if len(down) > 4:
                names += f"  +{len(down) - 4}"
            suffix = "" if unacked else "   (alarme reconhecido)"
            self.banner_lbl.configure(text=f"⚠  FORA DO AR ({len(down)}):  {names}{suffix}")
            self.btn_ack.configure(text="Reconhecer alarme" if unacked else "Reconhecido ✓",
                                   state="normal" if unacked else "disabled")
        else:
            self.alarm.stop()
            self._set_flash(False)
            self.acked.clear()

        # ---- nível amarelo: informa sem piscar e sem sirene
        warn = self._warn_targets()
        self.acked_warn &= {id(t) for t in warn}      # esquece o que já normalizou
        warn_unacked = [t for t in warn if id(t) not in self.acked_warn]
        yellow = bool(warn_unacked and self.monitoring and self.warn_banner_enabled)

        if yellow:
            nomes = ", ".join(self._warn_text(t) for t in warn_unacked[:3])
            if len(warn_unacked) > 3:
                nomes += f"  +{len(warn_unacked) - 3}"
            self.warn_lbl.configure(text=f"⚠  ATENÇÃO ({len(warn_unacked)}):  {nomes}")

        self._layout_alerts(red=red, yellow=yellow)

        # ---- barra de status: mostra sempre a maior gravidade
        if red:
            self.lbl_status_bar.configure(
                text=f"ALERTA — {len(down)} monitor(es) fora do ar", fg=C_FAIL)
        elif self.monitoring and warn:
            lentos = sum(1 for t in warn if t.status == STATUS_SLOW)
            inst = len(warn) - lentos
            partes = ([f"{lentos} lento(s)"] if lentos else []) + \
                     ([f"{inst} instável(is)"] if inst else [])
            self.lbl_status_bar.configure(text="Atenção — " + ", ".join(partes), fg=C_WARN)
        elif self.monitoring:
            self.lbl_status_bar.configure(text="Monitorando — todos os serviços OK", fg=C_OK)

    # ---------------- flash
    def _flash_tick(self):
        # pisca a ~2,2 Hz, abaixo do limite de 3 Hz das diretrizes de fotossensibilidade
        active = [t for t in self._down_targets() if id(t) not in self.acked]
        if self.monitoring and active:
            self._set_flash(not self._flash_on)
        elif self._flash_on:
            self._set_flash(False)
        self._later(450, self._flash_tick)

    def _set_flash(self, on):
        bg = C_ALARM_BG if on else C_BG
        hdr = C_ALARM_BG if on else C_PANEL
        self.configure(bg=bg)
        for w in (self.kpi_row, self.canvas, self.list_frame, self.empty, self.alerts,
                  self.page_mon):
            w.configure(bg=bg)
        self.header.configure(bg=hdr)
        for w in self.header.winfo_children():
            self._tint(w, hdr)
        for f in (self.banner, self.banner_lbl):
            f.configure(bg=C_FAIL if on else "#991b1b")
        for w in self.banner.winfo_children():
            self._tint_banner(w, C_FAIL if on else "#991b1b")
        for t in self.targets:
            card = self.cards.get(id(t))
            if card:
                card.set_flash(on and t.status == STATUS_OFFLINE and id(t) not in self.acked)
        self._flash_on = on

    def _tint(self, w, bg):
        try:
            if w.cget("bg") in (C_PANEL, C_ALARM_BG):
                w.configure(bg=bg)
        except tk.TclError:
            pass
        for c in w.winfo_children():
            self._tint(c, bg)

    def _tint_banner(self, w, bg):
        try:
            if w.cget("bg") in (C_FAIL, "#991b1b"):
                w.configure(bg=bg)
        except tk.TclError:
            pass
        for c in w.winfo_children():
            self._tint_banner(c, bg)

    # ---------------- KPIs
    def _update_kpis(self):
        active = [t for t in self.targets if t.enabled]
        online = [t for t in active if t.status in HEALTHY]
        offline = self._down_targets()
        lats = [t.latency_ms for t in online if t.latency_ms]
        total_checks = sum(t.checks for t in self.targets)
        total_oks = sum(t.oks for t in self.targets)

        warn = self._warn_targets()
        self.kpis["total"].configure(text=str(len(self.targets)))
        self.kpis["online"].configure(text=str(len(online)), fg=C_OK if online else C_TEXT)
        self.kpis["warn"].configure(text=str(len(warn)), fg=C_WARN if warn else C_TEXT)
        self.kpis["offline"].configure(text=str(len(offline)), fg=C_FAIL if offline else C_TEXT)
        self.kpis["avg"].configure(text=f"{int(sum(lats) / len(lats))} ms" if lats else "—")
        self.kpis["uptime"].configure(
            text=f"{total_oks / total_checks * 100:.2f}%" if total_checks else "—",
            fg=C_OK if total_checks and total_oks == total_checks else C_TEXT)

    def _on_close(self):
        self._closing = True
        self._stop_evt.set()
        self.alarm.shutdown()
        self._save()
        # cancela os callbacks pendentes antes de destruir a janela
        for aid in self._afters:
            try:
                self.after_cancel(aid)
            except (ValueError, tk.TclError):
                pass
        self._afters.clear()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
