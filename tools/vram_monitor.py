#!/usr/bin/env python3
"""
VRAM & Memory Monitor Widget (Windows Native / Zero VRAM Overhead)
-----------------------------------------------------------------
Projetado especificamente para Windows 11 com GPUs modernas (ex: AMD Radeon RX 9070 XT).
- Zero VRAM overhead: renderizado inteiramente via GDI/CPU pelo Tkinter (0.00 MB VRAM).
- Medição nativa de VRAM por processo via Performance Counters (PDH).
- Medição da capacidade total e LUID via DXGI 64-bit (sem o bug de 4GB do WMI de 32-bit).
- Medição de memória RAM física do sistema (GlobalMemoryStatusEx) e RAM por processo.
- Suporte a Modo Detalhado (Tabela de Processos) e Modo Widget Compacto (Always on Top).
- Alerta de transbordo: quando a VRAM acaba, o driver do Windows joga o excedente na RAM do sistema
  ("Shared Usage" no contador da GPU) em silêncio. O processo continua rodando, só que cada acesso a essa
  parte atravessa o PCIe. O monitor avisa quando um processo pesado de GPU passa de SPILL_GIB nessa memória.
- Sintoma medido do transbordo: a velocidade de geração do llama-server (tg_3s, lida dos logs por tg_watch.py)
  comparada com a melhor velocidade já vista para o mesmo modelo e faixa de contexto nesta máquina.
"""

import sys
import os
import re
import time
import threading
import subprocess  # no topo: importado dentro da thread de amostragem, com o Tk rodando, deu access violation
import ctypes
from ctypes import wintypes
import tkinter as tk
from tkinter import ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from tg_watch import TgWatch
except Exception:  # o monitor funciona sem o vigia de velocidade
    TgWatch = None
try:
    from pathlib import Path
    from bench_monitor import BenchMonitorPanel, pick_default_bench_dir
except Exception:
    BenchMonitorPanel = None
    pick_default_bench_dir = None
try:
    from live_stream_panel import LiveStreamPanel
except Exception:
    LiveStreamPanel = None

# Força codificação UTF-8 no Windows
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

try:
    import win32pdh
except ImportError:
    print("ERRO: O módulo 'win32pdh' (pywin32) é necessário.")
    print("Execute: .venv\\Scripts\\pip install pywin32")
    sys.exit(1)

# Transbordo: todo processo de GPU tem um pouco de memória compartilhada (buffers de staging; o llama-server
# do Gemma com 10 GiB de VRAM fica em ~0,36 GiB). Acima disto, num processo que já usa VRAM de verdade,
# é excedente que não coube na placa. O Qwen 27B transbordando mediu 0,77 GiB.
SPILL_GIB = 0.6
SPILL_MIN_DEDICATED_GIB = 1.0

# ==============================================================================
# Win32 & DXGI Structures & APIs
# ==============================================================================
kernel32 = ctypes.WinDLL("kernel32")
psapi = ctypes.WinDLL("psapi")
dxgi = ctypes.WinDLL("dxgi")

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_READ = 0x0010
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

class LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

class DXGI_ADAPTER_DESC1(ctypes.Structure):
    _fields_ = [
        ("Description", wintypes.WCHAR * 128),
        ("VendorId", wintypes.UINT),
        ("DeviceId", wintypes.UINT),
        ("SubSysId", wintypes.UINT),
        ("Revision", wintypes.UINT),
        ("DedicatedVideoMemory", ctypes.c_size_t),
        ("DedicatedSystemMemory", ctypes.c_size_t),
        ("SharedSystemMemory", ctypes.c_size_t),
        ("AdapterLuid", LUID),
        ("Flags", wintypes.UINT),
    ]

class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", wintypes.BYTE * 8)
    ]

class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]

class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]

def get_dxgi_adapters():
    """Detecta as GPUs físicas do sistema via DXGI 64-bit."""
    adapters = []
    Release_proto = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
    try:
        factory = ctypes.c_void_p()
        iid = GUID(0x770aae78, 0xf26f, 0x4dba, (ctypes.c_ubyte * 8)(0xa8, 0x29, 0x25, 0x3c, 0x83, 0xd1, 0xb3, 0x87))
        if dxgi.CreateDXGIFactory1(ctypes.byref(iid), ctypes.byref(factory)) != 0 or not factory.value:
            return adapters

        vtable = ctypes.cast(factory, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        try:
            EnumAdapters1_proto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p))
            EnumAdapters1 = EnumAdapters1_proto(vtable[12])
            GetDesc1_proto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(DXGI_ADAPTER_DESC1))

            i = 0
            while True:
                adapter = ctypes.c_void_p()
                if EnumAdapters1(factory, i, ctypes.byref(adapter)) != 0 or not adapter.value:
                    break
                avtable = ctypes.cast(adapter, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                try:
                    GetDesc1 = GetDesc1_proto(avtable[10])
                    desc = DXGI_ADAPTER_DESC1()
                    if GetDesc1(adapter, ctypes.byref(desc)) == 0:
                        if desc.DedicatedVideoMemory > 0:
                            luid_str = f"0x{desc.AdapterLuid.HighPart:08x}_0x{desc.AdapterLuid.LowPart:08x}".lower()
                            adapters.append({
                                "name": str(desc.Description),
                                "dedicated_vram": desc.DedicatedVideoMemory,
                                "shared_memory": desc.SharedSystemMemory,
                                "luid": luid_str
                            })
                finally:
                    Release_proto(avtable[2])(adapter)
                i += 1
        finally:
            Release_proto(vtable[2])(factory)
    except Exception as e:
        print(f"Aviso DXGI: {e}")
    return adapters

def get_system_ram():
    """Retorna estatísticas de RAM física da máquina."""
    stat = MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
        total = stat.ullTotalPhys
        avail = stat.ullAvailPhys
        used = total - avail
        pct = (used / total) * 100 if total > 0 else 0
        return {
            "total": total,
            "used": used,
            "free": avail,
            "percent": pct
        }
    return {"total": 0, "used": 0, "free": 0, "percent": 0}

class PROCESSENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_char * 260)
    ]

dxgi.CreateDXGIFactory1.argtypes = [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
dxgi.CreateDXGIFactory1.restype = ctypes.c_long

kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MEMORYSTATUSEX)]
kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL

kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE

kernel32.Process32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32)]
kernel32.Process32First.restype = wintypes.BOOL

kernel32.Process32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32)]
kernel32.Process32Next.restype = wintypes.BOOL

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE

kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS_EX), wintypes.DWORD]
psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

# Cache de nomes de processos e RAM
_proc_name_cache = {}

def refresh_process_names_snapshot():
    """Tira um snapshot de todos os processos do Windows para resolver PIDs de sistema como dwm.exe."""
    global _proc_name_cache
    TH32CS_SNAPPROCESS = 0x00000002
    h_snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if h_snap and h_snap != INVALID_HANDLE_VALUE:
        snap_cache = {}
        try:
            pe = PROCESSENTRY32()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32)
            if kernel32.Process32First(h_snap, ctypes.byref(pe)):
                while True:
                    exe_name = pe.szExeFile.decode("ansi", errors="ignore")
                    snap_cache[pe.th32ProcessID] = exe_name
                    if not kernel32.Process32Next(h_snap, ctypes.byref(pe)):
                        break
        finally:
            kernel32.CloseHandle(h_snap)
        _proc_name_cache = snap_cache

_model_cache = {}
MODEL_PROCS = ("llama-server.exe", "strata.exe")


def get_model_name(pid, exe_name):
    """Qual modelo um processo de inferência carregou, lido da linha de comando (uma vez por PID).

    llama-server: o --model (os filhos do router e as bancadas têm; o router pai não tem nenhum).
    strata.exe: o motor do Strata, que só serve o Flash-Next Coder."""
    if exe_name.lower() not in MODEL_PROCS:
        return None
    if pid in _model_cache:
        return _model_cache[pid]
    nome = None
    try:
        cmd = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"],
            capture_output=True, text=True, timeout=10, creationflags=0x08000000).stdout  # CREATE_NO_WINDOW
        if exe_name.lower() == "strata.exe":
            nome = "Flash-Next Coder (Strata)"
        else:
            m = re.search(r'(?:--model|-m)\s+"?([^"]+?\.gguf)"?(?:\s|$)', cmd)
            nome = os.path.basename(m.group(1)).removesuffix(".gguf") if m else "router (sem modelo)"
    except Exception:
        pass
    _model_cache[pid] = nome
    return nome


def get_process_ram_detail(pid):
    """Retorna (nome, working_set_bytes, private_bytes)."""
    if pid not in _proc_name_cache:
        refresh_process_names_snapshot()
    name = _proc_name_cache.get(pid, f"Processo [{pid}]")
    ram_bytes = 0
    priv_bytes = 0
    h_proc_mem = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if h_proc_mem:
        try:
            pmc = PROCESS_MEMORY_COUNTERS_EX()
            pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS_EX)
            if psapi.GetProcessMemoryInfo(h_proc_mem, ctypes.byref(pmc), ctypes.sizeof(pmc)):
                ram_bytes = pmc.WorkingSetSize
                priv_bytes = pmc.PrivateUsage
        finally:
            kernel32.CloseHandle(h_proc_mem)
    return name, ram_bytes, priv_bytes


def get_process_info(pid):
    """Obtém o nome do executável e a memória RAM de um processo."""
    name, ram_bytes, _ = get_process_ram_detail(pid)
    return name, ram_bytes


def sample_ram_processes(limit=40):
    """Coleta top processos por consumo de RAM fisica (Working Set)."""
    refresh_process_names_snapshot()
    pids = list(_proc_name_cache.keys())
    rows = []
    for pid in pids:
        if pid in (0, 4):
            continue
        name, ws, priv = get_process_ram_detail(pid)
        if ws > 0:
            rows.append({"pid": pid, "name": name, "ram": ws, "private": priv})
    rows.sort(key=lambda r: r["ram"], reverse=True)
    return rows[:limit]

# ==============================================================================
# GPU & VRAM Sampler Engine
# ==============================================================================
class VRAMSampler:
    def __init__(self):
        self._sample_tick = 0
        self._last_ram_procs = []
        self.adapters = get_dxgi_adapters()
        if self.adapters:
            # Seleciona a GPU principal (maior VRAM dedicada)
            self.primary_gpu = max(self.adapters, key=lambda a: a["dedicated_vram"])
        else:
            self.primary_gpu = {
                "name": "GPU Compatível com DirectX",
                "dedicated_vram": 16 * (1024**3),
                "luid": ""
            }

    def sample(self):
        """Coleta amostragem pontual de VRAM por processo, VRAM do adaptador e RAM."""
        ram_info = get_system_ram()
        
        vram_adapter_used = 0
        shared_adapter_used = 0
        proc_vram_map = {}
        proc_shared_map = {}
        
        # Coleta via PDH
        try:
            q = win32pdh.OpenQuery()
            try:
                c_proc = win32pdh.AddCounter(q, "\\GPU Process Memory(*)\\Dedicated Usage")
                c_adapt = win32pdh.AddCounter(q, "\\GPU Adapter Memory(*)\\Dedicated Usage")
                c_proc_sh = win32pdh.AddCounter(q, "\\GPU Process Memory(*)\\Shared Usage")
                c_adapt_sh = win32pdh.AddCounter(q, "\\GPU Adapter Memory(*)\\Shared Usage")
                win32pdh.CollectQueryData(q)
                time.sleep(0.02)
                win32pdh.CollectQueryData(q)
                
                procs_raw = win32pdh.GetFormattedCounterArray(c_proc, win32pdh.PDH_FMT_LARGE)
                adapts_raw = win32pdh.GetFormattedCounterArray(c_adapt, win32pdh.PDH_FMT_LARGE)
                procs_sh_raw = win32pdh.GetFormattedCounterArray(c_proc_sh, win32pdh.PDH_FMT_LARGE)
                adapts_sh_raw = win32pdh.GetFormattedCounterArray(c_adapt_sh, win32pdh.PDH_FMT_LARGE)
                
                # Adapters
                target_luid = self.primary_gpu.get("luid", "")
                for k, v in adapts_raw.items():
                    if target_luid and target_luid in k.lower():
                        vram_adapter_used = max(vram_adapter_used, v)
                    elif not target_luid and v > vram_adapter_used:
                        vram_adapter_used = v
                
                for k, v in adapts_sh_raw.items():
                    if not target_luid or target_luid in k.lower():
                        shared_adapter_used = max(shared_adapter_used, v)

                # Memória compartilhada (RAM do sistema usada pela GPU) por processo
                for k, v in procs_sh_raw.items():
                    m = re.match(r"pid_(\d+)", k)
                    if m and v > 0 and (not target_luid or target_luid in k.lower()):
                        pid = int(m.group(1))
                        proc_shared_map[pid] = proc_shared_map.get(pid, 0) + v

                # Processes
                for k, v in procs_raw.items():
                    if v > 0:
                        m = re.match(r"pid_(\d+)", k)
                        if m:
                            pid = int(m.group(1))
                            proc_vram_map[pid] = proc_vram_map.get(pid, 0) + v
            finally:
                win32pdh.CloseQuery(q)
        except Exception as e:
            # Fallback seguro caso haja erro temporário de PDH
            pass

        # O total vem SEMPRE do adaptador. A soma dos processos conta duas vezes: a superfície de cada janela
        # entra no app que a criou e também no dwm.exe, que a abre para compor a tela. Só serve de último recurso.
        total_proc_vram = sum(proc_vram_map.values())
        if vram_adapter_used == 0:
            vram_adapter_used = total_proc_vram

        # Detalha os processos
        process_list = []
        for pid, vram_bytes in proc_vram_map.items():
            name, ram_bytes = get_process_info(pid)
            shared_bytes = proc_shared_map.get(pid, 0)
            process_list.append({
                "pid": pid,
                "name": name,
                "model": get_model_name(pid, name) if vram_bytes >= SPILL_MIN_DEDICATED_GIB * 1024**3 else None,
                "vram": vram_bytes,
                "shared": shared_bytes,
                "ram": ram_bytes,
                "spill": (shared_bytes >= SPILL_GIB * 1024**3
                          and vram_bytes >= SPILL_MIN_DEDICATED_GIB * 1024**3),
            })

        # Ordena por uso de VRAM desc
        process_list.sort(key=lambda p: p["vram"], reverse=True)

        # Processos pesados (modelos): os buffers deles não são compartilhados com o dwm, então o número é honesto.
        # O resto do sistema sai por diferença, que é o único jeito de não contar janelas duas vezes.
        heavy_vram = sum(p["vram"] for p in process_list if p["vram"] >= SPILL_MIN_DEDICATED_GIB * 1024**3)
        rest_vram = max(0, vram_adapter_used - heavy_vram)

        gpu_total_vram = self.primary_gpu["dedicated_vram"]
        vram_pct = (vram_adapter_used / gpu_total_vram) * 100 if gpu_total_vram > 0 else 0
        vram_free = max(0, gpu_total_vram - vram_adapter_used)

        self._sample_tick += 1
        if self._sample_tick % 2 == 1 or not self._last_ram_procs:
            self._last_ram_procs = sample_ram_processes(45)

        return {
            "gpu_name": self.primary_gpu["name"],
            "vram_total": gpu_total_vram,
            "vram_used": vram_adapter_used,
            "vram_free": vram_free,
            "heavy_vram": heavy_vram,
            "rest_vram": rest_vram,
            "vram_pct": vram_pct,
            "ram_total": ram_info["total"],
            "ram_used": ram_info["used"],
            "ram_free": ram_info["free"],
            "ram_pct": ram_info["percent"],
            "shared_used": shared_adapter_used,
            "spills": [p for p in process_list if p["spill"]],
            "processes": process_list,
            "ram_processes": self._last_ram_procs,
        }

# ==============================================================================
# GUI - Interface Tkinter (Zero VRAM)
# ==============================================================================
class VRAMMonitorApp:
    def __init__(self, root):
        self.root = root
        self.root.title("⚡ VRAM & Memory Guard")
        self.root.geometry("1080x740")
        self.root.minsize(420, 200)

        self.sampler = VRAMSampler()
        self.tg_watch = TgWatch() if TgWatch else None
        self.tg_state = []
        self.always_on_top = False
        self.is_mini_mode = False
        self.refresh_interval = 1.0  # segundos
        self.running = True
        self.current_data = None
        self.filter_query = ""
        self.sort_col = "vram"
        self.sort_desc = True
        self.ram_sort_col = "ram"
        self.ram_sort_desc = True
        self.bench_panel = None
        self.live_panel = None

        # Paleta de Cores Escura Elegante (Estilo HUD moderno)
        self.colors = {
            "bg": "#121214",
            "card_bg": "#1a1a1e",
            "card_border": "#2a2a30",
            "fg": "#f4f4f5",
            "muted": "#a1a1aa",
            "accent_vram": "#38bdf8",     # Ciano elétrico
            "accent_ram": "#a855f7",      # Roxo elegante
            "bar_bg": "#27272a",
            "good": "#22c55e",            # Verde < 70%
            "warn": "#eab308",            # Amarelo 70-85%
            "danger": "#ef4444",          # Vermelho > 85%
            "row_alt": "#161619"
        }

        self.root.configure(bg=self.colors["bg"])
        self.setup_styles()
        self.build_ui()

        # Inicia thread de amostragem contínua
        self.thread = threading.Thread(target=self._worker_loop, daemon=True)
        self.thread.start()

        # Agenda atualização da UI na main thread
        self.root.after(100, self._ui_update_loop)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def setup_styles(self):
        style = ttk.Style()
        style.theme_use("clam")

        # Customiza Treeview
        style.configure("Custom.Treeview",
                        background=self.colors["card_bg"],
                        foreground=self.colors["fg"],
                        fieldbackground=self.colors["card_bg"],
                        borderwidth=0,
                        font=("Segoe UI", 9),
                        rowheight=24)
        style.configure("Custom.Treeview.Heading",
                        background="#202026",
                        foreground=self.colors["muted"],
                        font=("Segoe UI Semibold", 9),
                        borderwidth=0)
        style.map("Custom.Treeview",
                  background=[("selected", "#2e2e38")],
                  foreground=[("selected", "#38bdf8")])
        style.map("Custom.Treeview.Heading",
                  background=[("active", "#2a2a34")])

    def build_ui(self):
        # Frame Principal
        self.main_frame = tk.Frame(self.root, bg=self.colors["bg"], padx=12, pady=10)
        self.main_frame.pack(fill=tk.BOTH, expand=True)

        # -------------------------------------------------------------
        # 1. Header com controles rápidos
        # -------------------------------------------------------------
        header = tk.Frame(self.main_frame, bg=self.colors["bg"])
        header.pack(fill=tk.X, pady=(0, 8))

        self.title_lbl = tk.Label(header, text="⚡ VRAM & Memory Guard",
                                  font=("Segoe UI", 11, "bold"),
                                  fg=self.colors["fg"], bg=self.colors["bg"])
        self.title_lbl.pack(side=tk.LEFT)

        # Botões de Controle
        btn_frame = tk.Frame(header, bg=self.colors["bg"])
        btn_frame.pack(side=tk.RIGHT)

        self.btn_pin = tk.Button(btn_frame, text="📌 Fixar",
                                 font=("Segoe UI", 8),
                                 bg=self.colors["card_bg"], fg=self.colors["muted"],
                                 activebackground="#3f3f46", activeforeground="#ffffff",
                                 relief=tk.FLAT, padx=6, pady=2,
                                 command=self.toggle_pin)
        self.btn_pin.pack(side=tk.RIGHT, padx=(4, 0))

        self.btn_mode = tk.Button(btn_frame, text="🗕 Mini Widget",
                                  font=("Segoe UI", 8),
                                  bg=self.colors["card_bg"], fg=self.colors["muted"],
                                  activebackground="#3f3f46", activeforeground="#ffffff",
                                  relief=tk.FLAT, padx=6, pady=2,
                                  command=self.toggle_mini_mode)
        self.btn_mode.pack(side=tk.RIGHT, padx=4)

        # -------------------------------------------------------------
        # 2. Card de Resumo de Recursos (VRAM & RAM)
        # -------------------------------------------------------------
        self.card_summary = tk.Frame(self.main_frame, bg=self.colors["card_bg"],
                                     highlightbackground=self.colors["card_border"],
                                     highlightthickness=1, padx=10, pady=8)
        self.card_summary.pack(fill=tk.X, pady=(0, 10))

        # --- Linha VRAM ---
        vram_row = tk.Frame(self.card_summary, bg=self.colors["card_bg"])
        vram_row.pack(fill=tk.X, pady=(0, 2))

        self.lbl_gpu_name = tk.Label(vram_row, text="GPU: Detectando...",
                                     font=("Segoe UI Semibold", 9),
                                     fg=self.colors["accent_vram"], bg=self.colors["card_bg"])
        self.lbl_gpu_name.pack(side=tk.LEFT)

        self.lbl_vram_vals = tk.Label(vram_row, text="-- / -- GB (0%)",
                                      font=("Consolas", 9, "bold"),
                                      fg=self.colors["fg"], bg=self.colors["card_bg"])
        self.lbl_vram_vals.pack(side=tk.RIGHT)

        # Canvas da Barra de VRAM
        self.cv_vram = tk.Canvas(self.card_summary, height=9, bg=self.colors["bar_bg"],
                                 highlightthickness=0)
        self.cv_vram.pack(fill=tk.X, pady=(2, 4))

        self.lbl_vram_free = tk.Label(self.card_summary, text="Margem Livre: -- GB",
                                      font=("Segoe UI", 8),
                                      fg=self.colors["muted"], bg=self.colors["card_bg"], anchor="w")
        self.lbl_vram_free.pack(fill=tk.X, pady=(0, 2))

        # Transbordo: memória da GPU que foi parar na RAM do sistema (via PCIe)
        self.lbl_spill = tk.Label(self.card_summary, text="Transbordo para a RAM: --",
                                  font=("Segoe UI", 8),
                                  fg=self.colors["muted"], bg=self.colors["card_bg"], anchor="w")
        self.lbl_spill.pack(fill=tk.X, pady=(0, 2))
        self.spilling = False

        # Velocidade de geração do llama-server contra a referência (sintoma medido do transbordo)
        self.lbl_tg = tk.Label(self.card_summary, text="Geração: nenhum llama-server gerando agora",
                               font=("Segoe UI", 8),
                               fg=self.colors["muted"], bg=self.colors["card_bg"], anchor="w")
        self.lbl_tg.pack(fill=tk.X, pady=(0, 6))
        self.slow = False

        # --- Linha RAM ---
        ram_row = tk.Frame(self.card_summary, bg=self.colors["card_bg"])
        ram_row.pack(fill=tk.X, pady=(2, 2))

        lbl_ram_title = tk.Label(ram_row, text="Memória RAM do Sistema",
                                 font=("Segoe UI Semibold", 9),
                                 fg=self.colors["accent_ram"], bg=self.colors["card_bg"])
        lbl_ram_title.pack(side=tk.LEFT)

        self.lbl_ram_vals = tk.Label(ram_row, text="-- / -- GB (0%)",
                                     font=("Consolas", 9, "bold"),
                                     fg=self.colors["fg"], bg=self.colors["card_bg"])
        self.lbl_ram_vals.pack(side=tk.RIGHT)

        # Canvas da Barra de RAM
        self.cv_ram = tk.Canvas(self.card_summary, height=9, bg=self.colors["bar_bg"],
                                highlightthickness=0)
        self.cv_ram.pack(fill=tk.X, pady=(2, 4))

        self.lbl_ram_free = tk.Label(self.card_summary, text="Margem Livre: -- GB",
                                     font=("Segoe UI", 8),
                                     fg=self.colors["muted"], bg=self.colors["card_bg"], anchor="w")
        self.lbl_ram_free.pack(fill=tk.X)

        # -------------------------------------------------------------
        # 3. Seção Detalhada: Notebook Unificado (Escondível no Mini Mode)
        # -------------------------------------------------------------
        self.table_container = tk.Frame(self.main_frame, bg=self.colors["bg"])
        self.table_container.pack(fill=tk.BOTH, expand=True)

        self.nb = ttk.Notebook(self.table_container)
        self.nb.pack(fill=tk.BOTH, expand=True)

        self.tab_mem = tk.Frame(self.nb, bg=self.colors["bg"])
        self.nb.add(self.tab_mem, text="⚡ VRAM & RAM")

        # Barra de Pesquisa e Filtro
        filter_bar = tk.Frame(self.tab_mem, bg=self.colors["bg"])
        filter_bar.pack(fill=tk.X, pady=(6, 6))

        lbl_filter = tk.Label(filter_bar, text="Filtrar:", font=("Segoe UI", 8),
                              fg=self.colors["muted"], bg=self.colors["bg"])
        lbl_filter.pack(side=tk.LEFT, padx=(0, 4))

        self.ent_filter = tk.Entry(filter_bar, font=("Segoe UI", 8),
                                   bg=self.colors["card_bg"], fg=self.colors["fg"],
                                   insertbackground=self.colors["fg"],
                                   relief=tk.FLAT, highlightbackground=self.colors["card_border"],
                                   highlightthickness=1)
        self.ent_filter.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.ent_filter.bind("<KeyRelease>", self.on_filter_change)

        self.lbl_proc_count = tk.Label(filter_bar, text="0 processos",
                                       font=("Segoe UI", 8),
                                       fg=self.colors["muted"], bg=self.colors["bg"])
        self.lbl_proc_count.pack(side=tk.RIGHT)

        # PanedWindow vertical: VRAM em cima + RAM embaixo
        mem_paned = tk.PanedWindow(self.tab_mem, orient=tk.VERTICAL, bg=self.colors["bg"], sashwidth=5, sashrelief="flat")
        mem_paned.pack(fill=tk.BOTH, expand=True)

        # --- Painel VRAM ---
        vram_pane = tk.Frame(mem_paned, bg=self.colors["bg"])
        tk.Label(vram_pane, text="GPU / VRAM por Processo", font=("Segoe UI Semibold", 8),
                 fg=self.colors["accent_vram"], bg=self.colors["bg"], anchor="w").pack(fill=tk.X, pady=(0, 2))
        tree_frame = tk.Frame(vram_pane, bg=self.colors["card_bg"],
                              highlightbackground=self.colors["card_border"],
                              highlightthickness=1)
        tree_frame.pack(fill=tk.BOTH, expand=True)

        columns = ("name", "pid", "vram", "vram_pct", "shared", "ram")
        self.tree = ttk.Treeview(tree_frame, columns=columns, show="headings",
                                 style="Custom.Treeview", selectmode="browse")

        self.tree.heading("name", text="Processo", command=lambda: self.set_sort("name"))
        self.tree.heading("pid", text="PID", command=lambda: self.set_sort("pid"))
        self.tree.heading("vram", text="VRAM (conta janelas 2x)", command=lambda: self.set_sort("vram"))
        self.tree.heading("vram_pct", text="% VRAM", command=lambda: self.set_sort("vram_pct"))
        self.tree.heading("shared", text="Transbordo", command=lambda: self.set_sort("shared"))
        self.tree.heading("ram", text="RAM (Working Set)", command=lambda: self.set_sort("ram"))

        self.tree.column("name", width=190, minwidth=120)
        self.tree.column("pid", width=65, minwidth=50, anchor="center")
        self.tree.column("vram", width=110, minwidth=90, anchor="e")
        self.tree.column("vram_pct", width=75, minwidth=60, anchor="center")
        self.tree.column("shared", width=90, minwidth=70, anchor="e")
        self.tree.column("ram", width=120, minwidth=90, anchor="e")
        self.tree.tag_configure("spill", foreground=self.colors["danger"])

        scrollbar = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)

        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        # --- Painel RAM ---
        ram_pane = tk.Frame(mem_paned, bg=self.colors["bg"])
        tk.Label(ram_pane, text="RAM Física do Sistema (Top Processos)", font=("Segoe UI Semibold", 8),
                 fg=self.colors["accent_ram"], bg=self.colors["bg"], anchor="w").pack(fill=tk.X, pady=(4, 2))
        ram_frame = tk.Frame(ram_pane, bg=self.colors["card_bg"],
                             highlightbackground=self.colors["card_border"],
                             highlightthickness=1)
        ram_frame.pack(fill=tk.BOTH, expand=True)

        ram_cols = ("name", "pid", "ram", "ram_pct", "private")
        self.tree_ram = ttk.Treeview(ram_frame, columns=ram_cols, show="headings",
                                     style="Custom.Treeview", selectmode="browse")
        self.tree_ram.heading("name", text="Processo", command=lambda: self.set_ram_sort("name"))
        self.tree_ram.heading("pid", text="PID", command=lambda: self.set_ram_sort("pid"))
        self.tree_ram.heading("ram", text="RAM (Working Set)", command=lambda: self.set_ram_sort("ram"))
        self.tree_ram.heading("ram_pct", text="% RAM", command=lambda: self.set_ram_sort("ram_pct"))
        self.tree_ram.heading("private", text="Privado (Commit)", command=lambda: self.set_ram_sort("private"))

        self.tree_ram.column("name", width=220, minwidth=120)
        self.tree_ram.column("pid", width=70, minwidth=50, anchor="center")
        self.tree_ram.column("ram", width=130, minwidth=90, anchor="e")
        self.tree_ram.column("ram_pct", width=80, minwidth=60, anchor="center")
        self.tree_ram.column("private", width=130, minwidth=90, anchor="e")

        ram_sb = ttk.Scrollbar(ram_frame, orient=tk.VERTICAL, command=self.tree_ram.yview)
        self.tree_ram.configure(yscrollcommand=ram_sb.set)
        self.tree_ram.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        ram_sb.pack(side=tk.RIGHT, fill=tk.Y)

        mem_paned.add(vram_pane, minsize=140, stretch="always")
        mem_paned.add(ram_pane, minsize=140, stretch="always")

        # --- Aba 2: Bancadas ---
        if BenchMonitorPanel is not None and pick_default_bench_dir is not None:
            self.bench_panel = BenchMonitorPanel(self.nb, pick_default_bench_dir(), embedded=True)
            self.nb.add(self.bench_panel, text="📊 Bancadas")

        # --- Aba 3: Live Output / MCP ---
        if LiveStreamPanel is not None:
            self.live_panel = LiveStreamPanel(self.nb)
            self.nb.add(self.live_panel, text="📡 Live Output / MCP")

        # -------------------------------------------------------------
        # 4. Status Bar no Rodapé
        # -------------------------------------------------------------
        self.status_bar = tk.Frame(self.main_frame, bg=self.colors["bg"])
        self.status_bar.pack(fill=tk.X, pady=(6, 0))

        self.lbl_status = tk.Label(self.status_bar,
                                   text="Monitor: 0.00 MB VRAM (GDI CPU Puro) | Intervalo: 1.0s",
                                   font=("Segoe UI", 8),
                                   fg="#71717a", bg=self.colors["bg"])
        self.lbl_status.pack(side=tk.LEFT)

    def toggle_pin(self):
        """Alterna Always on Top."""
        self.always_on_top = not self.always_on_top
        self.root.attributes("-topmost", self.always_on_top)
        if self.always_on_top:
            self.btn_pin.config(text="📌 Fixado", fg="#38bdf8", bg="#27272a")
        else:
            self.btn_pin.config(text="📌 Fixar", fg=self.colors["muted"], bg=self.colors["card_bg"])

    def toggle_mini_mode(self):
        """Alterna entre Widget Mini Compacto e Modo Detalhado com Tabela."""
        self.is_mini_mode = not self.is_mini_mode
        if self.is_mini_mode:
            self.table_container.pack_forget()
            self.status_bar.pack_forget()
            self.btn_mode.config(text="🗖 Expandir")
            self.root.geometry("440x230")
            self.root.resizable(True, False)
        else:
            self.table_container.pack(fill=tk.BOTH, expand=True)
            self.status_bar.pack(fill=tk.X, pady=(6, 0))
            self.btn_mode.config(text="🗕 Mini Widget")
            self.root.geometry("1080x740")
            self.root.resizable(True, True)

    def set_sort(self, col):
        if self.sort_col == col:
            self.sort_desc = not self.sort_desc
        else:
            self.sort_col = col
            self.sort_desc = True
        self.update_table_view()

    def set_ram_sort(self, col):
        if self.ram_sort_col == col:
            self.ram_sort_desc = not self.ram_sort_desc
        else:
            self.ram_sort_col = col
            self.ram_sort_desc = True
        self.update_table_view()

    def on_filter_change(self, event=None):
        self.filter_query = self.ent_filter.get().strip().lower()
        self.update_table_view()

    def _worker_loop(self):
        """Loop de amostragem em segundo plano."""
        while self.running:
            try:
                data = self.sampler.sample()
                if self.tg_watch:
                    try:
                        self.tg_state = self.tg_watch.poll()
                    except Exception:
                        self.tg_state = []
                self.current_data = data
            except Exception as e:
                log_erro("worker")
            time.sleep(self.refresh_interval)

    def _ui_update_loop(self):
        """Atualização periódica dos componentes visuais."""
        if not self.running:
            return

        if self.current_data:
            self.render_summary(self.current_data)
            if not self.is_mini_mode:
                self.update_table_view()

        self.root.after(800, self._ui_update_loop)

    def draw_progress_bar(self, canvas, pct, color):
        """Desenha uma barra de progresso suave sem dependência pesada."""
        canvas.delete("all")
        w = canvas.winfo_width()
        h = canvas.winfo_height()
        if w < 10:
            return
        fill_w = int(w * min(1.0, max(0.0, pct / 100.0)))
        if fill_w > 0:
            canvas.create_rectangle(0, 0, fill_w, h, fill=color, outline="")

    def get_status_color(self, pct):
        if pct < 70:
            return self.colors["good"]
        elif pct < 85:
            return self.colors["warn"]
        else:
            return self.colors["danger"]

    def render_summary(self, data):
        # Nome da GPU
        gpu_label = data["gpu_name"]
        if len(gpu_label) > 28:
            gpu_label = gpu_label[:26] + "..."
        self.lbl_gpu_name.config(text=f"GPU: {gpu_label}")

        # VRAM
        vram_used_gb = data["vram_used"] / (1024**3)
        vram_total_gb = data["vram_total"] / (1024**3)
        vram_pct = data["vram_pct"]
        vram_color = self.get_status_color(vram_pct)

        self.lbl_vram_vals.config(
            text=f"{vram_used_gb:.2f} / {vram_total_gb:.2f} GB ({vram_pct:.1f}%)",
            fg=vram_color
        )
        self.draw_progress_bar(self.cv_vram, vram_pct, vram_color)

        vram_free_gb = data["vram_free"] / (1024**3)
        self.lbl_vram_free.config(
            text=(f"Livre: {vram_free_gb:.2f} GB · modelos: {data.get('heavy_vram', 0) / 1024**3:.2f} GB · "
                  f"resto do sistema: {data.get('rest_vram', 0) / 1024**3:.2f} GB")
        )

        self.render_spill(data)

        # RAM
        ram_used_gb = data["ram_used"] / (1024**3)
        ram_total_gb = data["ram_total"] / (1024**3)
        ram_pct = data["ram_pct"]
        ram_color = self.get_status_color(ram_pct)

        self.lbl_ram_vals.config(
            text=f"{ram_used_gb:.2f} / {ram_total_gb:.2f} GB ({ram_pct:.1f}%)",
            fg=ram_color
        )
        self.draw_progress_bar(self.cv_ram, ram_pct, ram_color)

        ram_free_gb = data["ram_free"] / (1024**3)
        self.lbl_ram_free.config(
            text=f"Margem Livre: {ram_free_gb:.2f} GB de RAM física livre"
        )

    def render_spill(self, data):
        """Alerta de transbordo: linha vermelha no card (aparece também no Mini Widget) e título da janela."""
        spills = data.get("spills") or []
        if spills:
            txt = " | ".join(f"{p.get('model') or p['name']} {p['shared'] / 1024**3:.2f} GB" for p in spills)
            self.lbl_spill.config(text=f"⚠ TRANSBORDO para a RAM via PCIe: {txt}",
                                  fg="#ffffff", bg=self.colors["danger"])
            self.root.title("⚠ TRANSBORDO · VRAM & Memory Guard")
            if not self.spilling:
                try:
                    import winsound
                    winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                except Exception:
                    pass
        else:
            sh = data.get("shared_used", 0) / 1024**3
            self.lbl_spill.config(text=f"Transbordo para a RAM: nenhum ({sh:.2f} GB compartilhados no total)",
                                  fg=self.colors["muted"], bg=self.colors["card_bg"])
            self.root.title("⚡ VRAM & Memory Guard")
        self.spilling = bool(spills)
        self.loaded_models = [(p["model"], p["vram"]) for p in data.get("processes") or [] if p.get("model")]
        self.render_tg()

    def render_tg(self):
        """Linha da velocidade de geração; vermelha quando cai abaixo de LIMIAR da referência."""
        estados = self.tg_state or []
        if not estados:
            carregados = [m for m in getattr(self, "loaded_models", []) if m[0] != "router (sem modelo)"]
            if carregados:
                txt = " | ".join(f"{n} ({v / 1024**3:.2f} GB)" for n, v in carregados)
                self.lbl_tg.config(text=f"Modelo carregado: {txt} · sem gerar agora (lendo prompt ou ocioso)",
                                   fg=self.colors["accent_vram"],
                                   bg=self.colors["card_bg"])
            else:
                self.lbl_tg.config(text="Geração: nenhum modelo carregado na GPU",
                                   fg=self.colors["muted"], bg=self.colors["card_bg"])
            self.slow = False
            return
        partes = []
        for e in estados:
            nome = e["modelo"].removesuffix(".gguf")
            if len(nome) > 28:
                nome = nome[:26] + "…"
            ref = f"ref {e['referencia']:.0f}" if e["referencia"] else "calibrando"
            partes.append(f"{nome} {e['tg']:.0f} t/s ({ref}, {e['faixa']})")
        lentos = [e for e in estados if e["lento"]]
        if lentos:
            self.lbl_tg.config(text="⚠ GERAÇÃO LENTA (provável transbordo): " + " | ".join(partes),
                               fg="#ffffff", bg=self.colors["danger"])
            if not self.spilling:
                self.root.title("⚠ GERAÇÃO LENTA · VRAM & Memory Guard")
            if not self.slow:
                try:
                    import winsound
                    winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                except Exception:
                    pass
        else:
            self.lbl_tg.config(text="Geração: " + " | ".join(partes),
                               fg=self.colors["good"], bg=self.colors["card_bg"])
        self.slow = bool(lentos)

    def update_table_view(self):
        if not self.current_data:
            return

        procs = self.current_data["processes"]
        total_vram = self.current_data["vram_total"]

        # Filtro
        if self.filter_query:
            procs = [p for p in procs if self.filter_query in p["name"].lower() or self.filter_query in str(p["pid"])]

        # Ordenação
        def sort_key(p):
            if self.sort_col == "name":
                return p["name"].lower()
            elif self.sort_col == "pid":
                return p["pid"]
            elif self.sort_col == "ram":
                return p["ram"]
            elif self.sort_col == "shared":
                return p.get("shared", 0)
            elif self.sort_col == "vram_pct":
                return p["vram"]
            else: # vram
                return p["vram"]

        procs.sort(key=sort_key, reverse=self.sort_desc)

        self.lbl_proc_count.config(text=f"{len(procs)} processos ativos")

        # Atualiza itens na Treeview preservando seleção se possível
        selected = self.tree.selection()
        selected_pid = None
        if selected:
            vals = self.tree.item(selected[0], "values")
            if vals and len(vals) > 1:
                selected_pid = vals[1]

        self.tree.delete(*self.tree.get_children())

        for p in procs:
            pid = p["pid"]
            name = p["name"]
            vram_b = p["vram"]
            ram_b = p["ram"]

            # Formatação VRAM
            if vram_b >= 1024**3:
                vram_str = f"{vram_b / (1024**3):.2f} GB"
            else:
                vram_str = f"{vram_b / (1024**2):.1f} MB"

            # Formatação % VRAM
            pct_val = (vram_b / total_vram) * 100 if total_vram > 0 else 0
            pct_str = f"{pct_val:.1f}%" if pct_val >= 0.1 else "< 0.1%"

            # Formatação RAM
            if ram_b >= 1024**3:
                ram_str = f"{ram_b / (1024**3):.2f} GB"
            elif ram_b > 0:
                ram_str = f"{ram_b / (1024**2):.1f} MB"
            else:
                ram_str = "-"

            sh_b = p.get("shared", 0)
            if sh_b >= 1024**3:
                sh_str = f"{sh_b / (1024**3):.2f} GB"
            elif sh_b > 0:
                sh_str = f"{sh_b / (1024**2):.0f} MB"
            else:
                sh_str = "-"
            item_id = self.tree.insert("", tk.END, values=(name, pid, vram_str, pct_str, sh_str, ram_str),
                                       tags=("spill",) if p.get("spill") else ())
            if selected_pid and str(pid) == str(selected_pid):
                self.tree.selection_set(item_id)

        # Atualiza tabela de RAM
        ram_procs = list(self.current_data.get("ram_processes") or [])
        total_ram = self.current_data.get("ram_total") or 1
        if self.filter_query:
            ram_procs = [p for p in ram_procs if self.filter_query in p["name"].lower() or self.filter_query in str(p["pid"])]

        def ram_sort_key(p):
            if self.ram_sort_col == "name":
                return p["name"].lower()
            if self.ram_sort_col == "pid":
                return p["pid"]
            if self.ram_sort_col == "private":
                return p.get("private", 0)
            return p.get("ram", 0)

        ram_procs.sort(key=ram_sort_key, reverse=self.ram_sort_desc)
        sel_ram = self.tree_ram.selection()
        sel_ram_pid = None
        if sel_ram:
            vals = self.tree_ram.item(sel_ram[0], "values")
            if vals and len(vals) > 1:
                sel_ram_pid = vals[1]
        self.tree_ram.delete(*self.tree_ram.get_children())
        for p in ram_procs:
            rb = p["ram"]
            pb = p.get("private", 0)
            r_str = f"{rb / (1024**3):.2f} GB" if rb >= 1024**3 else f"{rb / (1024**2):.1f} MB"
            p_str = f"{pb / (1024**3):.2f} GB" if pb >= 1024**3 else f"{pb / (1024**2):.1f} MB"
            pct_r = (rb / total_ram) * 100
            pct_r_str = f"{pct_r:.1f}%" if pct_r >= 0.1 else "< 0.1%"
            iid = self.tree_ram.insert("", tk.END, values=(p["name"], p["pid"], r_str, pct_r_str, p_str))
            if sel_ram_pid and str(p["pid"]) == str(sel_ram_pid):
                self.tree_ram.selection_set(iid)

    def on_close(self):
        self.running = False
        if self.bench_panel:
            self.bench_panel.stop()
        if self.live_panel:
            self.live_panel.stop()
        self.root.destroy()

# ==============================================================================
# Main Entry Point
# ==============================================================================
def main():
    root = tk.Tk()
    app = VRAMMonitorApp(root)
    root.mainloop()

CRASH_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "logs", "vram_monitor_erros.txt")


def log_erro(onde):
    """pythonw não tem console: sem isto, um erro fecha a janela (ou congela o painel) sem deixar rastro."""
    import traceback
    try:
        os.makedirs(os.path.dirname(CRASH_LOG), exist_ok=True)
        with open(CRASH_LOG, "a", encoding="utf-8") as f:
            f.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} {onde} (python {sys.version.split()[0]}, {sys.executable})\n")
            traceback.print_exc(file=f)
    except Exception:
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log_erro("main")
        raise
