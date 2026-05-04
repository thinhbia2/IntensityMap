from pathlib import Path
import csv
import math
import queue
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from nanonisTCPIP import nanonisTCP, FolMe, Current, ZCtrl, BiasSpectr, DigLines, AtomTrack, Pattern, Piezo, Bias, Util
import numpy as np

import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from datetime import datetime

@dataclass
class ConnectionConfig:
    ip: str = "127.0.0.1"
    port: int = 6501
    max_buf_size: int = 4096


@dataclass
class GridConfig:
    x0: float = 0.0
    y0: float = 0.0
    width: float = 12.0
    height: float = 12.0
    nx: int = 20
    ny: int = 20
    angle: float = 0.0
    scan_bias: float = 0.0
    scan_current: float = 0.0
    serpentine: bool = False
    output_folder: str = ""


@dataclass
class AtomTrackingConfig:
    enabled: bool = False
    anchor_x: float = 0.0
    anchor_y: float = 0.0
    dwell_lines: int = 2
    tracking_dwell_s: float = 120.0


@dataclass
class BiasSpectroscopyConfig:
    enabled: bool = True
    spec_current: float = 0.0


@dataclass
class SpectrometerConfig:
    enabled: bool = False
    collect_apd: bool = False
    acquire_time_s: float = 60.1
    pulse_width_s: float = 0.1
    
@dataclass
class APDConfig:
    enabled: bool = False
    acquire_time_s: float = 0.5

class GridRunner:
    def __init__(
        self,
        gui,
        log_fn: Callable[[str], None],
        progress_fn: Callable[[int, int], None],
    ):
        self.gui = gui
        self.log_fn = log_fn
        self.progress_fn = progress_fn
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_v = None
        self.last_i = None
        self._last_track_xyz_t: Optional[Tuple[float, float, float, float]] = None
        self._latest_drift_nm_s: Tuple[float, float, float] = (0.0, 0.0, 0.0)
        self.spec_vi_rows: List[Tuple[float, float]] = []
        self.apd_vi_rows: List[Tuple[float, float]] = []
        self.apd_maps = []
        self.apd_conditions = []

    def start(
        self,
        grid: GridConfig,
        track: AtomTrackingConfig,
        bias_spec: BiasSpectroscopyConfig,
        spectrometer: SpectrometerConfig,
        apd: APDConfig,
        spec_vi_rows: List[Tuple[float, float]],
        apd_vi_rows: List[Tuple[float, float]],
    ) -> None:
        if self._thread and self._thread.is_alive():
            raise RuntimeError("Grid run is already active")
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            args=(grid, track, bias_spec, spectrometer, apd, spec_vi_rows, apd_vi_rows),
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _track_and_update_drift(self, track: AtomTrackingConfig, grid: GridConfig) -> Tuple[float, float, float]:
        self.log_fn("Atom tracking: move to anchor")                    
        self.ramp_to_vi(target_v=grid.scan_bias, target_i=grid.scan_current)
        time.sleep(0.5)
        self.gui.folme.XYPosSet(track.anchor_x, track.anchor_y, True)
        time.sleep(0.5)
        self.gui.atomtrack.CtrlSet(0, 1)  # modulation on
        self.gui.atomtrack.CtrlSet(1, 1)  # controller on
        self.gui.atomtrack.CtrlSet(2, 1)  # drift measurement on

        time.sleep(track.tracking_dwell_s)
        self.gui.atomtrack.DriftComp()
        self.gui.atomtrack.CtrlSet(2, 0)
        self.gui.atomtrack.CtrlSet(1, 0)
        self.gui.atomtrack.CtrlSet(0, 0)

        self.gui.log_drift()

    def _line_points(self, grid: GridConfig, j: int):
        dx = grid.width / grid.nx
        dy = grid.height / grid.ny

        theta = -math.radians(grid.angle)
        c = math.cos(theta)
        s = math.sin(theta)

        xs = list(range(grid.nx))
        if grid.serpentine and (j % 2 == 1):
            xs = list(reversed(xs))

        pts = []

        # local y: bottom row is j=0
        y_local = -grid.height / 2 + (j + 0.5) * dy

        for i in xs:
            # local x: left column is i=0
            x_local = -grid.width / 2 + (i + 0.5) * dx

            # rotate local point around center
            x_rot = x_local * c - y_local * s
            y_rot = x_local * s + y_local * c

            # translate to lab coordinates
            x_m = grid.x0 + x_rot
            y_m = grid.y0 + y_rot

            pts.append((i, j, x_m, y_m))

        return pts

    def _run(
        self,
        grid: GridConfig,
        track: AtomTrackingConfig,
        bias_spec: BiasSpectroscopyConfig,
        spectrometer: SpectrometerConfig,
        apd: APDConfig,
        spec_vi_rows: List[Tuple[float, float]],
        apd_vi_rows: List[Tuple[float, float]],
    ) -> None:
        #out_path = Path(grid.output_folder).expanduser().resolve()
        #out_path.mkdir(parents=True, exist_ok=True)
        #ts = datetime.now().strftime("%y%m%d_%H%M%S") 
        total = grid.nx * grid.ny
        self.log_fn(f"Starting grid run: {grid.nx}x{grid.ny} ({total} points)")
        #self.log_fn(f"spec_grid_log_{ts}.txt")
        try:
            self.last_v = self.gui.bias.Get()
            self.last_i = self.gui.zctrl.SetpntGet()
            original_v = self.last_v
            original_i = self.last_i
            self.log_fn(f"Initial VI: V={self.gui.format_display(self.last_v,3)}V, I={self.gui.format_display(self.last_i,3)}")
        except Exception as exc:
            self.log_fn(f"Warning: failed to read initial VI: {exc}")
            self.last_v = 0.0
            self.last_i = 0.0
            original_v = 0.0
            original_i = 0.0

        # build effective APD conditions ONCE
        self.apd_conditions = []
        cur_v = self.last_v
        cur_i = self.last_i

        spec_offset = 0
        apd_offset = 0

        if spectrometer.collect_apd:
            spec_offset = len(self.apd_conditions)
            if spec_vi_rows:
                for v, i_val in spec_vi_rows:
                    if v is not None:
                        cur_v = v
                    if i_val is not None:
                        cur_i = i_val
                    self.apd_conditions.append((cur_v, cur_i))
            else:
                self.apd_conditions.append((cur_v, cur_i))

        if apd.enabled:
            apd_offset = len(self.apd_conditions)
            if apd_vi_rows:
                for v, i_val in apd_vi_rows:
                    if v is not None:
                        cur_v = v
                    if i_val is not None:
                        cur_i = i_val
                    self.apd_conditions.append((cur_v, cur_i))
            else:
                self.apd_conditions.append((cur_v, cur_i))

        self.apd_maps = [
            [[0.0 for _ in range(grid.nx)] for _ in range(grid.ny)]
            for _ in range(len(self.apd_conditions))
        ]

        if spectrometer.collect_apd or apd.enabled:
            self.gui.controller.send_start_to_picoharp(int(self.gui.apd_acquire_time.get()*1000))
        
        try:
            for j in range(grid.ny):
                for i, _j, x_m, y_m in self._line_points(grid, j):
                    # MOVE
                    self.ramp_to_vi(target_v=grid.scan_bias, target_i=grid.scan_current)
                    self.gui.folme.XYPosSet(x_m, y_m, True)
                    time.sleep(1)

                    # BIAS SPEC
                    if bias_spec.enabled:
                        self.ramp_to_vi(target_v=None, target_i=bias_spec.spec_current)
                        time.sleep(1)
                        self.gui.bias_spectr.Start()
                        time.sleep(1)
                    
                    # SPECTROMETER
                    if spectrometer.enabled:
                        if spec_vi_rows:
                            for k, (v, i_val) in enumerate(spec_vi_rows):
                                self.ramp_to_vi(target_v=v, target_i=i_val)
                                self.gui.diglines.Pulse(port=self.gui.trigger_pin.get())
                                time.sleep(self.gui.pulse_pause.get())
                                if spectrometer.collect_apd:
                                    intensity = self.gui.controller.tcp_client2(-1, -1)
                                    self.apd_maps[spec_offset + k][j][i] = intensity
                        else:
                            self.apd_conditions.append((cur_v, cur_i))
                            self.gui.diglines.Pulse(port=self.gui.trigger_pin.get())
                            time.sleep(self.gui.pulse_pause.get())
                            if spectrometer.collect_apd:
                                intensity = self.gui.controller.tcp_client2(-1, -1)
                                self.apd_maps[spec_offset][j][i] = intensity

                    #APD
                    if apd.enabled:
                        if apd_vi_rows:
                            for k, (v, i_val) in enumerate(apd_vi_rows):
                                self.ramp_to_vi(target_v=v, target_i=i_val)
                                time.sleep(self.gui.apd_acquire_time.get())
                                intensity = self.gui.controller.tcp_client2(-1, -1)
                                self.apd_maps[apd_offset + k][j][i] = intensity
                        else:
                            self.apd_conditions.append((cur_v, cur_i))
                            intensity = self.gui.controller.tcp_client2(-1, -1)
                            time.sleep(self.gui.apd_acquire_time.get())
                            self.apd_maps[apd_offset][j][i] = intensity

                if track.enabled and not self._stop.is_set():
                    if ((j + 1) % track.dwell_lines) == 0:
                        try:
                            self.log_fn(f"Finished line {j + 1}/{grid.ny}; running atom tracking")
                            self._track_and_update_drift(track, grid)
                            time.sleep(0.5)
                        except NotImplementedError as exc:
                            self.log_fn(f"Atom tracking hook not wired yet: {exc}")
                            raise
        finally:
            if spectrometer.collect_apd or apd.enabled:
                self.gui.controller.send_stop_to_picoharp()
                self.gui.save_apd_maps()
            self.ramp_to_vi(target_v=original_v, target_i=original_i)
            self.log_fn("Grid run completed")
            #if spectrometer.enabled:
            #    self.gui.diglines.OutStatusSet(port=self.gui.trigger_pin.get(), status=0)
            self.gui.after(0, self.gui.on_scan_finished)

    def stop_requested(self):
        return self._stop.is_set()

    def ramp_to_vi(self, target_v=None, target_i=None, steps=20, delay_s=0.1):
        tol_v = 1e-6
        tol_i = 1e-15
        start_v = self.last_v
        start_i = self.last_i

        end_i = start_i if target_i is None else target_i
        end_v = start_v if target_v is None else target_v

        v_changed = (target_v is not None) and (abs(end_v - start_v) >= tol_v)
        i_changed = (target_i is not None) and (abs(end_i - start_i) >= tol_i)

        if not v_changed and not i_changed:
            return

        for k in range(1, steps + 1):
            frac = k / steps
            v_now = start_v + (end_v - start_v) * frac
            i_now = start_i + (end_i - start_i) * frac

            if target_v is not None:
                self.gui.bias.Set(v_now)

            if target_i is not None:
                self.gui.zctrl.SetpntSet(i_now)

            time.sleep(delay_s)

        self.last_v = end_v
        self.last_i = end_i
        #self.log_fn(f"Change VI: V={self.gui.format_display(end_v,3)}, I={self.gui.format_display(end_i,3)}")

class SpecGridGUI(ttk.Frame):
    def __init__(self, parent_frame, controller):
        super().__init__(parent_frame)
        self.controller = controller

        self.log_queue: "queue.Queue[str]" = queue.Queue()

        self.connection_cfg = ConnectionConfig()
        self.grid_cfg = GridConfig()
        self.track_cfg = AtomTrackingConfig()
        self.bias_spec_cfg = BiasSpectroscopyConfig()
        self.spectrometer_cfg = SpectrometerConfig()
        self.apd_cfg = APDConfig()


        self.adapter: Optional[NanonisAdapter] = None
        self.runner: Optional[GridRunner] = None
        self.spec_vi_rows: List[Tuple[float, float]] = []
        self.apd_vi_rows: List[Tuple[float, float]] = []

        self.x0_value = 0.0
        self.y0_value = 0.0
        self.width_value = 0.0
        self.height_value = 0.0
        self.angle_value = 0.0
        self.output_folder_value = ""

        self.anchor_x_value = 0.0
        self.anchor_y_value = 0.0

        self._build_ui()
        self._after_id = self.after(100, self._drain_log_queue)

    def _build_ui(self) -> None:
        root = ttk.Frame(self, padding=10)
        root.pack(fill="both", expand=True)

        top = ttk.Frame(root)
        top.pack(fill="x")

        left = ttk.Frame(top)
        left.pack(side="left", fill="both", expand=True)
        right = ttk.Frame(top)
        right.pack(side="left", fill="both", expand=True, padx=(10, 0))

        self._connection_panel(left)
        self._grid_panel(left)
        self._tracking_panel(right)
        self._bias_spec_panel(right)
        self._spectrometer_panel(right)
        self._apd_panel(right)
        self._control_panel(root)
        self._log_panel(root)

    def _connection_panel(self, parent):
        frm = ttk.LabelFrame(parent, text="Connection", padding=8)
        frm.pack(fill="x", pady=(0, 8))

        self.nanonis_connected = tk.BooleanVar(value=False)
        self.pico_connected = tk.BooleanVar(value=False)

        ttk.Checkbutton(frm, text="Connect Nanonis",
                        variable=self.nanonis_connected,
                        command=self.toggle_nanonis).pack(anchor="w")

        ttk.Checkbutton(frm, text="Connect Picoquant",
                        variable=self.pico_connected,
                        command=self.toggle_pico).pack(anchor="w")

    def toggle_nanonis(self):
        if self.nanonis_connected.get():
            ip = self.controller.server1_ip.get()
            port = self.controller.server1_port.get()

            self.log(f"Connecting to Nanonis at {ip}:{port}")

            self.tcp = nanonisTCP(ip, port)
            ok = self.tcp.connect()

            if not ok:
                raise ConnectionError("Failed to connect to Nanonis")

            # create modules
            self.folme = FolMe(self.tcp)
            self.current = Current(self.tcp)
            self.zctrl = ZCtrl(self.tcp)
            self.bias_spectr = BiasSpectr(self.tcp)
            self.diglines = DigLines(self.tcp)
            self.atomtrack = AtomTrack(self.tcp)
            self.pattern = Pattern(self.tcp)
            self.piezo = Piezo(self.tcp)
            self.bias = Bias(self.tcp)
            self.util = Util(self.tcp)

            self.runner = GridRunner(self, self.log, self.update_progress)
            nx, ny, x, y, w, h, angle = self.pattern.GridGet()
            path = self.util.SessionPathGet()

            self.nx_var.set(nx)
            self.ny_var.set(ny)
            self.x0_value = x
            self.y0_value = y
            self.width_value = w
            self.height_value = h
            self.angle_value = angle
            self.output_folder_value = str(Path(path).expanduser().resolve())

            bias_now = self.bias.Get()
            current_now = self.zctrl.SetpntGet()

            self.scan_bias_value = bias_now
            self.scan_current_value = current_now
            self.spec_current_value = current_now

            self.scan_bias_var.set(self.format_display(self.scan_bias_value, 5))
            self.scan_current_var.set(self.format_display(self.scan_current_value, 5))
            self.bias_spec_current_var.set(self.format_display(self.spec_current_value, 5))

            anchor_x, anchor_y = self.folme.XYPosGet()
            self.anchor_x_value = anchor_x
            self.anchor_y_value = anchor_y
            self.refresh_display_values()

            self.log("Connected and loaded grid from Nanonis")

        else:
            try:
                self.tcp.close_socket()
            except:
                pass
            self.tcp = None
            self.runner = None
            self.log("Disconnected")

    def toggle_pico(self):
        if self.pico_connected.get():
            try:
                ok = self.controller.picoharp_connect()

                if ok:
                    self.controller.picoharp_running = True
                    self.log("PicoHarp connected")
                else:
                    self.controller.picoharp_running = False
                    self.pico_connected.set(False)
                    self.log("PicoHarp connection failed")

            except Exception as exc:
                self.controller.picoharp_running = False
                self.pico_connected.set(False)
                self.log(f"PicoHarp connect error: {exc}")

        else:
            # disconnect
            try:
                if hasattr(self.controller, "sock") and self.controller.sock:
                    self.controller.sock.close()
                    self.controller.sock = None
            except Exception:
                pass

            self.controller.picoharp_running = False
            self.log("PicoHarp disconnected")

    def refresh_display_values(self):
        self.x0_var.set(self.format_display(self.x0_value, 5))
        self.y0_var.set(self.format_display(self.y0_value, 5))
        self.width_var.set(self.format_display(self.width_value, 3))
        self.height_var.set(self.format_display(self.height_value, 3))
        self.angle_var.set(self.format_display(self.angle_value, 4))
        self.scan_bias_var.set(self.format_display(self.scan_bias_value, 3))
        self.scan_current_var.set(self.format_display(self.scan_current_value, 3))
        self.bias_spec_current_var.set(self.format_display(self.spec_current_value, 3))
        self.anchor_x_var.set(self.format_display(self.anchor_x_value, 6))
        self.anchor_y_var.set(self.format_display(self.anchor_y_value, 6))
        self.output_folder_var.set(self.output_folder_value)

    def read_display_values(self):
        self.x0_value = self.controller.parse_input(self.x0_var.get())
        self.y0_value = self.controller.parse_input(self.y0_var.get())
        self.width_value = self.controller.parse_input(self.width_var.get())
        self.height_value = self.controller.parse_input(self.height_var.get())
        self.angle_value = self.controller.parse_input(self.angle_var.get())
        self.scan_bias_value = self.controller.parse_input(self.scan_bias_var.get())
        self.scan_current_value = self.controller.parse_input(self.scan_current_var.get())
        self.spec_current_value = self.controller.parse_input(self.bias_spec_current_var.get())
        self.anchor_x_value = self.controller.parse_input(self.anchor_x_var.get())
        self.anchor_y_value = self.controller.parse_input(self.anchor_y_var.get())
        try:
            val = self.output_folder_var.get().strip()
            if val:
                self.output_folder_value = str(Path(val).expanduser().resolve())
        except Exception:
            pass

    def _grid_panel(self, parent: ttk.Frame) -> None:
        frm = ttk.LabelFrame(parent, text="Grid", padding=8)
        frm.pack(fill="x")
        self.x0_var = tk.StringVar(value="0")
        self.y0_var = tk.StringVar(value="0")
        self.width_var = tk.StringVar(value="0")
        self.height_var = tk.StringVar(value="0")
        self.angle_var = tk.StringVar(value="0.0")
        self.nx_var = tk.IntVar(value=self.grid_cfg.nx)
        self.ny_var = tk.IntVar(value=self.grid_cfg.ny)
        self.scan_bias_var = tk.StringVar(value="0")
        self.scan_current_var = tk.StringVar(value="0")
        self.serp_var = tk.BooleanVar(value=self.grid_cfg.serpentine)
        self.output_folder_var = tk.StringVar(value="")
        labels_vars = [
            ("Xc (m)", self.x0_var),
            ("Yc (m)", self.y0_var),
            ("Width (m)", self.width_var),
            ("Height (m)", self.height_var),
            ("Nx", self.nx_var),
            ("Ny", self.ny_var),
            ("Angle (deg)", self.angle_var),
            ("Scan Bias (V)", self.scan_bias_var),
            ("Scan Current (A)", self.scan_current_var),
            ("Saved Path", self.output_folder_var),
        ]
        for r, (label, var) in enumerate(labels_vars):
            self._row_entry(frm, r, label, var, width=16)

        ttk.Checkbutton(
            frm,
            text="Serpentine scan",
            variable=self.serp_var
        ).grid(row=len(labels_vars), column=0, columnspan=2, sticky="w", pady=(6, 0))

    def _tracking_panel(self, parent: ttk.Frame) -> None:
        frm = ttk.LabelFrame(parent, text="Atom Tracking", padding=8)
        frm.pack(fill="x", pady=(0, 8))
        self.track_enabled_var = tk.BooleanVar(value=self.track_cfg.enabled)
        self.anchor_x_var = tk.StringVar(value="0")
        self.anchor_y_var = tk.StringVar(value="0")
        self.track_lines_var = tk.IntVar(value=2)
        self.track_dwell_min_var = tk.DoubleVar(value=1.0)  # minutes
        ttk.Checkbutton(frm, text="Enable atom tracking", variable=self.track_enabled_var).grid(
            row=0, column=0, columnspan=2, sticky="w"
        )
        self._row_entry(frm, 1, "Anchor X (m)", self.anchor_x_var)
        self._row_entry(frm, 2, "Anchor Y (m)", self.anchor_y_var)
        self._row_entry(frm, 3, "Interval (lines)", self.track_lines_var)
        self._row_entry(frm, 4, "Tracking dwell (min)", self.track_dwell_min_var)

    def _bias_spec_panel(self, parent: ttk.Frame) -> None:
        frm = ttk.LabelFrame(parent, text="Bias Spectroscopy", padding=8)
        frm.pack(fill="x", pady=(0, 8))

        self.bias_enabled_var = tk.BooleanVar(value=True)
        self.bias_spec_current_var = tk.StringVar(value="0")

        ttk.Checkbutton(frm, text="Enable bias spectroscopy",
                        variable=self.bias_enabled_var).grid(row=0, column=0, columnspan=2, sticky="w")
        self._row_entry(frm, 1, "Spec Current (A)", self.bias_spec_current_var)

    def _spectrometer_panel(self, parent: ttk.Frame) -> None:
        frm = ttk.LabelFrame(parent, text="Spectrometer", padding=8)
        frm.pack(fill="x")

        self.spec_enabled = tk.BooleanVar()
        self.spec_collect_apd_var = tk.BooleanVar(value=False)
        self.trigger_pin = tk.StringVar(value="D8")
        self.pulse_width = tk.DoubleVar(value=0.1)
        self.pulse_pause = tk.DoubleVar(value=60.1)

        ttk.Checkbutton(frm, text="Enable Spectrometer",
                        variable=self.spec_enabled).grid(row=0, column=0, sticky="w")
        ttk.Checkbutton(frm, text="Collecting APD",
                        variable=self.spec_collect_apd_var).grid(row=0, column=1, columnspan=2, sticky="w")

        self._row_entry(frm, 1, "Trigger Pin (e.g. D8)", self.trigger_pin)
        self._row_entry(frm, 2, "Acquire time (s)", self.pulse_pause)

        self.spec_vi_txt_var = tk.StringVar(value="")
        ttk.Button(frm, text="Load VI txt", command=self.load_spec_vi_txt).grid(row=3, column=0, sticky="w")
        self.spec_vi_text = tk.Text(frm, height=6, width=30, wrap="none")
        self.spec_vi_text.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.spec_vi_text.insert("1.0", "No spectrometer VI file loaded")
        self.spec_vi_text.config(state="disabled")

    def _apd_panel(self, parent):
        frm = ttk.LabelFrame(parent, text="APD Mapping", padding=8)
        frm.pack(fill="x")

        self.apd_enabled = tk.BooleanVar()
        self.apd_acquire_time = tk.DoubleVar(value=1.0)

        ttk.Checkbutton(frm, text="Enable APD mapping",
                        variable=self.apd_enabled).grid(row=0, column=0, sticky="w")

        self._row_entry(frm, 1, "Acquire time (s)", self.apd_acquire_time)

        self.apd_vi_txt_var = tk.StringVar(value="")
        ttk.Button(frm, text="Load VI txt", command=self.load_apd_vi_txt).grid(row=2, column=0, sticky="w")
        #ttk.Button(frm, text="Save APD maps", command=self.save_apd_maps).grid(row=2, column=1, sticky="w")
        self.apd_vi_text = tk.Text(frm, height=6, width=30, wrap="none")
        self.apd_vi_text.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.apd_vi_text.insert("1.0", "No APD VI file loaded")
        self.apd_vi_text.config(state="disabled")

    def _control_panel(self, parent: ttk.Frame) -> None:
        frm = ttk.LabelFrame(parent, text="Run Control", padding=8)
        frm.pack(fill="x", pady=(10, 10))
        btns = ttk.Frame(frm)
        btns.pack(fill="x")
        self.start_btn = ttk.Button(btns, text="Start Grid", command=self.start_grid)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(btns, text="Stop", command=self.stop_grid)
        self.stop_btn.pack(side="left", padx=(6, 0))
        self.test_anchor_btn = ttk.Button(btns, text="Test Move to Anchor", command=self.test_move_anchor)
        self.test_anchor_btn.pack(side="left", padx=(18, 0))
        self.progress_var = tk.StringVar(value="Idle")
        ttk.Label(frm, textvariable=self.progress_var).pack(anchor="w", pady=(6, 0))

    def _log_panel(self, parent: ttk.Frame) -> None:
        frm = ttk.LabelFrame(parent, text="Log", padding=8)
        frm.pack(fill="both", expand=True)
        self.log_text = tk.Text(frm, height=18, wrap="word")
        self.log_text.pack(fill="both", expand=True)
 
    def _on_units_entry_changed(self):
        try:
            self.read_display_values()
            self.refresh_display_values()
        except Exception:
            pass

    def _row_entry(self, parent: ttk.Frame, row: int, label: str, var, width: int = 12) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=2)
        entry = ttk.Entry(parent, textvariable=var, width=width)
        entry.grid(row=row, column=1, sticky="ew", pady=2)
        entry.bind("<FocusOut>", lambda e: self._on_units_entry_changed())
        parent.columnconfigure(1, weight=1)

    def pick_spec_vi_txt(self) -> None:
        path = filedialog.askopenfilename(
            title="Choose Spectrometer VI txt file",
            filetypes=[("Text files", "*.txt *.dat *.csv"), ("All files", "*.*")]
        )
        if path:
            self.spec_vi_txt_var.set(path)

    def pick_apd_vi_txt(self) -> None:
        path = filedialog.askopenfilename(
            title="Choose APD VI txt file",
            filetypes=[("Text files", "*.txt *.dat *.csv"), ("All files", "*.*")]
        )
        if path:
            self.apd_vi_txt_var.set(path)

    def load_spec_vi_txt(self) -> None:
        try:
            path = filedialog.askopenfilename(
                title="Load Spectrometer VI txt file",
                filetypes=[("Text files", "*.txt *.dat *.csv"), ("All files", "*.*")]
            )
            if not path:
                return
            rows = self._read_vi_file(Path(path))
            self.spec_vi_txt_var.set(path)
            self.spec_vi_rows = rows
            self._display_vi_rows(self.spec_vi_text, rows, "No spectrometer VI file loaded")
            self.log(f"Loaded spectrometer VI file: {path} ({len(rows)} rows)")
        except Exception as exc:
            messagebox.showerror("Spectrometer VI load failed", str(exc))
            self.log(f"Spectrometer VI load failed: {exc}")

    def load_apd_vi_txt(self) -> None:
        try:
            path = filedialog.askopenfilename(
                title="Load APD VI txt file",
                filetypes=[("Text files", "*.txt *.dat *.csv"), ("All files", "*.*")]
            )
            if not path:
                return
            rows = self._read_vi_file(Path(path))
            self.apd_vi_txt_var.set(path)
            self.apd_vi_rows = rows
            self._display_vi_rows(self.apd_vi_text, rows, "No APD VI file loaded")
            self.log(f"Loaded APD VI file: {path} ({len(rows)} rows)")
        except Exception as exc:
            messagebox.showerror("APD VI load failed", str(exc))
            self.log(f"APD VI load failed: {exc}")

    def _read_vi_file(self, path: Path):
        if not path.exists():
            raise FileNotFoundError(f"VI file not found: {path}")

        rows = []

        with path.open("r", encoding="utf-8") as f:
            raw_lines = [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]

        if not raw_lines:
            raise ValueError("VI file contains no usable data rows")

        header_parts = raw_lines[0].replace(",", " ").split()
        header_lower = [h.strip().lower() for h in header_parts]

        has_header = False
        mode = None

        if len(header_lower) == 1:
            if header_lower[0] in ("v", "voltage"):
                has_header = True
                mode = "v"
            elif header_lower[0] in ("i", "current"):
                has_header = True
                mode = "i"

        elif len(header_lower) >= 2:
            if header_lower[0] in ("v", "voltage") and header_lower[1] in ("i", "current"):
                has_header = True
                mode = "vi"
            elif header_lower[0] in ("i", "current") and header_lower[1] in ("v", "voltage"):
                has_header = True
                mode = "iv"

        data_lines = raw_lines[1:] if has_header else raw_lines

        if not has_header:
            first_parts = data_lines[0].replace("\t", " ").split()
            if len(first_parts) == 1:
                raise ValueError("Single-column VI file must have a header: V or I")
            mode = "vi"

        for idx, line in enumerate(data_lines, start=(2 if has_header else 1)):
            parts = line.replace("\t", " ").split()

            try:
                if mode == "v":
                    v = self.controller.parse_input(parts[0])
                    i = None

                elif mode == "i":
                    v = None
                    i = self.controller.parse_input(parts[0])

                elif mode == "vi":
                    if len(parts) == 1:
                        v = self.controller.parse_input(parts[0])
                        i = None
                    else:
                        v = self.controller.parse_input(parts[0])
                        i = self.controller.parse_input(parts[1])

                elif mode == "iv":
                    if len(parts) == 1:
                        i = self.controller.parse_input(parts[0])
                        v = None
                    else:
                        i = self.controller.parse_input(parts[0])
                        v = self.controller.parse_input(parts[1])

                else:
                    raise ValueError("Could not determine VI file format")

            except ValueError as exc:
                raise ValueError(f"Line {idx}: {exc}")

            if v is None and i is None:
                raise ValueError(f"Line {idx}: both V and I are missing")

            rows.append((v, i))

        if not rows:
            raise ValueError("VI file contains no usable data rows")

        return rows

    def _display_vi_rows(self, text_widget, rows, empty_message):
        text_widget.config(state="normal")
        text_widget.delete("1.0", "end")

        if not rows:
            text_widget.insert("1.0", empty_message)
        else:
            lines = ["V\tI"]
            for v, i in rows:
                v_str = self._format_vi_value(v, "V")
                i_str = self._format_vi_value(i, "I")
                lines.append(f"{v_str}\t{i_str}")
            text_widget.insert("1.0", "\n".join(lines))

        text_widget.config(state="disabled")

    def _format_vi_value(self, value: Optional[float], quantity: str) -> str:
        if value is None:
            return "-"

        if quantity == "V":
            return f"{self.format_display(value, 5)}"
        elif quantity == "I":
            return f"{self.format_display(value, 5)}"
        return self.format_display(value, 5)

    def save_apd_maps(self):
        try:
            if self.runner is None or not getattr(self.runner, "apd_maps", None):
                raise RuntimeError("No APD maps available")

            #output_folder = filedialog.askdirectory(title="Choose folder to save APD maps")
            #if not output_folder:
            #    return
            #folder = Path(folder)

            output_folder = Path(self.output_folder_value).expanduser().resolve()
            output_folder.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%y%m%d_%H%M%S") 

            for k, apd_map in enumerate(self.runner.apd_maps):
                v, i_val = self.runner.apd_conditions[k]

                v_str = self.format_display(v, 5) + "V"
                i_str = self.format_display(i_val, 5) + "A"

                safe_v = v_str.replace("/", "_")
                safe_i = i_str.replace("/", "_")

                out = output_folder / f"apd_map_{k:03d}_V_{safe_v}_I_{safe_i}_{ts}.txt"

                arr = np.flipud(np.array(apd_map, dtype=float))
                np.savetxt(out, arr, fmt="%.6g")

            #meta_path = output_folder / "apd_map_conditions.csv"
            #with meta_path.open("w", encoding="utf-8") as f:
            #    f.write("index,V,I\n")
            #    for k, (v, i_val) in enumerate(self.runner.apd_conditions):
            #        f.write(f"{k},{v},{i_val}\n")

            #self.log(f"Saved {len(self.runner.apd_maps)} APD maps + metadata to {output_folder}")
            self.log(f"Saved {len(self.runner.apd_maps)} APD maps to {output_folder}")

        except Exception as exc:
            messagebox.showerror("Save APD maps failed", str(exc))
            self.log(f"Save APD maps failed: {exc}")

    def _save_map_txt(self, path: Path, map_2d):
        import numpy as np
        arr = np.array(map_2d, dtype=float)
        arr = np.flipud(arr)   # bottom-left to top-left correction
        np.savetxt(path, arr, fmt="%.6g")

    def log(self, text: str) -> None:
        self.log_queue.put(f"[{time.strftime('%H:%M:%S')}] {text}")

    def _drain_log_queue(self):
        try:
            while True:
                line = self.log_queue.get_nowait()
                self.log_text.insert("end", line + "\n")
                self.log_text.see("end")
        except queue.Empty:
            pass

        # SAFE reschedule
        if self.winfo_exists():
            self._after_id = self.after(100, self._drain_log_queue)

    def destroy(self):
        if hasattr(self, "_after_id"):
            try:
                self.after_cancel(self._after_id)
            except Exception:
                pass
        super().destroy()

    def _read_configs(self):
        self.read_display_values()

        grid = GridConfig(
            x0=self.x0_value,
            y0=self.y0_value,
            width=self.width_value,
            height=self.height_value,
            angle=self.angle_value,
            nx=int(self.nx_var.get()),
            ny=int(self.ny_var.get()),
            scan_bias=self.scan_bias_value,
            scan_current=self.scan_current_value,
            serpentine=bool(self.serp_var.get()),
            output_folder=self.output_folder_value,
        )

        track = AtomTrackingConfig(
            enabled=bool(self.track_enabled_var.get()),
            anchor_x=self.anchor_x_value,
            anchor_y=self.anchor_y_value,
            dwell_lines=max(int(self.track_lines_var.get()), 1),
            tracking_dwell_s=float(self.track_dwell_min_var.get()) * 60.0,
        )

        bias_spec = BiasSpectroscopyConfig(
            enabled=bool(self.bias_enabled_var.get()),
            spec_current=self.spec_current_value,
        )

        spectrometer = SpectrometerConfig(
            enabled=bool(self.spec_enabled.get()),
            collect_apd=bool(self.spec_collect_apd_var.get()),
            acquire_time_s=float(self.pulse_pause.get()),
            pulse_width_s=float(self.pulse_width.get()),
        )

        apd = APDConfig(
            enabled=bool(self.apd_enabled.get()),
            acquire_time_s=float(self.apd_acquire_time.get()),
        )

        return grid, track, bias_spec, spectrometer, apd

    def connect(self) -> None:
        try:
            conn, _, _, _, _ = self._read_configs()
            self.adapter = NanonisAdapter(conn)
            self.adapter.connect()
            self.runner = GridRunner(self.adapter, self.log, self.update_progress)
            self.log("Connected to Nanonis")
        except Exception as exc:
            #messagebox.showerror("Connection error", str(exc))
            self.log(f"Connection failed: {exc}")

    def disconnect(self) -> None:
        try:
            if self.adapter:
                self.adapter.close()
            self.log("Disconnected")
        except Exception as exc:
            self.log(f"Disconnect warning: {exc}")

    def log_drift(self):
        if not hasattr(self, "piezo") or self.piezo is None:
            return

        status, vx, vy, vz, xsat, ysat, zsat, satlim = self.piezo.DriftCompGet()

        self.log(
            f"DriftComp: ON={status} | "
            f"vx={self.format_display(vx,4)}m/s, vy={self.format_display(vy,4)}m/s, vz={self.format_display(vz,4)}m/s, satlim = {self.format_display(satlim,4)}% "
            f"sat: x={xsat}, y={ysat}, z={zsat}"
        )

    def update_progress(self, done: int, total: int) -> None:
        self.after(0, lambda: self.progress_var.set(f"Progress: {done}/{total}"))

    def start_grid(self) -> None:
        try:
            grid, track, bias_spec, spectrometer, apd = self._read_configs()
            if not hasattr(self, "tcp") or self.tcp is None:
                raise RuntimeError("Connect to Nanonis first")
            if self.runner is None:
                raise RuntimeError("Runner not initialized")
            self.runner.start(
                grid, track, bias_spec, spectrometer, apd,
                self.spec_vi_rows, self.apd_vi_rows
            )
            self.progress_var.set("Running")
            self.start_btn.config(state="disabled")

        except Exception as exc:
            #messagebox.showerror("Start failed", str(exc))
            self.log(f"Start failed: {exc}")

    def stop_grid(self) -> None:
        if self.runner:
            self.runner.stop()
            self.log("Stop requested")

    def on_scan_finished(self):
        self.progress_var.set("Idle")
        self.start_btn.config(state="normal")

    def test_move_anchor(self) -> None:
        try:
            _, track, _, _, _ = self._read_configs()
            if not hasattr(self, "folme") or self.folme is None:
                raise RuntimeError("Connect to Nanonis first")
            self.folme.XYPosSet(track.anchor_x, track.anchor_y, True)
            self.log(f" Test atom tracking: move to anchor")
            time.sleep(0.2)
            self.atomtrack.CtrlSet(0, 1)  # modulation on
            self.atomtrack.CtrlSet(1, 1)  # controller on
            self.atomtrack.CtrlSet(2, 1)  # drift measurement on
            time.sleep(track.tracking_dwell_s)
            self.atomtrack.DriftComp()
            self.atomtrack.CtrlSet(2, 0)
            self.atomtrack.CtrlSet(1, 0)
            self.atomtrack.CtrlSet(0, 0)
            self.log_drift()
        except Exception as exc:
            #messagebox.showerror("Move failed", str(exc))
            self.log(f"Move failed: {exc}")

    def format_display(self, value, digits=5):
        abs_val = abs(value)

        if abs_val == 0:
            return "0"

        if abs_val < 1e-12:
            scale, unit = 1e15, "f"
        elif abs_val < 1e-9:
            scale, unit = 1e12, "p"
        elif abs_val < 1e-6:
            scale, unit = 1e9, "n"
        elif abs_val < 1e-3:
            scale, unit = 1e6, "u"
        elif abs_val < 1:
            scale, unit = 1e3, "m"
        elif abs_val < 1e3:
            scale, unit = 1, ""
        elif abs_val < 1e6:
            scale, unit = 1e-3, "K"
        elif abs_val < 1e9:
            scale, unit = 1e-6, "M"

        scaled = value * scale
        num_str = f"{scaled:.{digits}g}"

        return f"{num_str}{unit}"

if __name__ == "__main__":
    app = SpecGridGUI()
    app.mainloop()
