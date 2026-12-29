#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NetTrace Automated Schematic Interface Discovery, Cross-Page Multi-Hop Pin-to-SoC
Circuit Topology Tracer, and Hardware/ERC Diagnostic Engine.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from mcp_client import UniversalNetlistMCPClient


def fix_mojibake(text: str | None) -> str:
    """Recover GBK Chinese strings that Cadence OrCAD stored as Latin-1 codepoints."""
    if not text:
        return ""
    s = str(text)
    try:
        raw = s.encode("latin1")
        if any(b >= 0x80 for b in raw):
            return raw.decode("gbk")
    except Exception:
        pass
    return s


GLOBAL_GROUND_NETS = {
    "GND", "AGND", "PGND", "DGND", "SGND", "VSS", "AVSS", "GND_EARTH", "CHASSIS_GND"
}

POWER_NET_RE = re.compile(
    r"^(\+V|\-V|VCC|VDD|VIO|VA\d|VSYS|VBAT|VBUS|DVDD|AVDD|PVDD|3V3|5V|12V|1V8|1V2|24V|DC_\d+V|V_\w+|LDO_)",
    re.IGNORECASE,
)


def is_ground_net(net: str) -> bool:
    if not net:
        return False
    u = net.upper()
    return (
        u in GLOBAL_GROUND_NETS
        or u.endswith("_GND")
        or u.endswith("_PGND")
        or u.startswith("GND_")
        or u.startswith("SGND")
        or u == "IO_PGND"
    )


def is_global_power_rail(net: str, net_degree: int = 0) -> bool:
    if not net or net == "NC" or is_ground_net(net):
        return False
    if net_degree >= 25:
        return True
    u = net.upper()
    if u in {"+V3.3S", "+V3.3AL", "+V5AL", "+V5S", "+V12S", "+V1.8S", "VSYS", "VIO18_PMU", "VIO18_PMU_AVDD", "+V3.3_SYS"}:
        return True
    if POWER_NET_RE.match(u) and net_degree >= 14:
        return True
    return False


def is_any_power_net(net: str, net_degree: int = 0) -> bool:
    if not net or net == "NC" or is_ground_net(net):
        return False
    u = net.upper()
    return bool(POWER_NET_RE.match(u)) or ("PWR" in u and "EN" not in u and "FLT" not in u and "FLG" not in u) or ("VDD" in u and "EN" not in u) or ("V12" in u and "EN" not in u) or ("V3P3" in u) or ("V1P8" in u) or net_degree >= 28


def signal_polarity(name: str) -> str | None:
    """Detect differential pair P or N polarity from net or pin name."""
    if not name:
        return None
    u = name.upper().strip()
    # Strip trailing _R / _C / * markers
    u = re.sub(r"(_R|_C|\*)$", "", u)
    if u.startswith("+DATA") or u.endswith("+") or u.endswith("D+"):
        return "P"
    if u.startswith("-DATA") or u.endswith("-") or u.endswith("D-"):
        return "N"
    # Common suffixes
    p_pats = [
        r"(TX|RX|AUX|D\d|DA\d|DAC|CK|CLK|LN\d|L\d|USB|DP\d?_TX\d?|CH\d?|MDI\d|SBU)_?P\d*$",
        r"(SSTX|SSRX)P\d*$",
        r"_DP\d*$",
        r"AUXP$",
        r"TXP$",
        r"RXP$",
        r"CKP$",
        r"D[0-3]P$",
        r"P_T\d[A-C]$",
    ]
    n_pats = [
        r"(TX|RX|AUX|D\d|DA\d|DAC|CK|CLK|LN\d|L\d|USB|DP\d?_TX\d?|CH\d?|MDI\d|SBU)_?(N|M)\d*$",
        r"(SSTX|SSRX)(N|M)\d*$",
        r"_(DN|DM)\d*$",
        r"AUXN$",
        r"TXN$",
        r"RXN$",
        r"CKN$",
        r"D[0-3]N$",
        r"N_T\d[A-C]$",
    ]
    for pat in p_pats:
        if re.search(pat, u):
            return "P"
    for pat in n_pats:
        if re.search(pat, u):
            return "N"
    return None


def pin_sort_key(pin: str) -> tuple[int, int, str]:
    s = str(pin)
    if s.isdigit():
        return (0, int(s), s)
    m = re.match(r"^([A-Za-z]+)(\d+)$", s)
    if m:
        return (1, int(m.group(2)), m.group(1))
    return (2, 999, s)


def _mux_tokens(pin_name: str) -> list[str]:
    """Split Rockchip pipe-separated pin mux strings into clean non-placeholder tokens."""
    if not pin_name:
        return []
    out: list[str] = []
    for raw in str(pin_name).split("|"):
        tok = raw.strip().strip("_- ").upper()
        if not tok or len(tok) < 2 or re.fullmatch(r"[-_]+", tok):
            continue
        out.append(tok)
    return out


def extract_gpio_number(pin_name: str, net_name: str = "") -> str | None:
    """Return canonical GPIO number such as GPIO2_B0 (strips _D/_U flags and _M0 mux suffixes)."""
    for text in (pin_name, net_name):
        for tok in _mux_tokens(text):
            m = re.match(r"^GPIO(\d+)_([A-D])(\d+)", tok)
            if m:
                return f"GPIO{m.group(1)}_{m.group(2)}{m.group(3)}"
        m2 = re.search(r"(?<![A-Z0-9_])GPIO(\d+)_([A-D])(\d+)(?!\d)", str(text or "").upper())
        if m2:
            return f"GPIO{m2.group(1)}_{m2.group(2)}{m2.group(3)}"
    return None


def _clean_func_token(tok: str) -> str:
    t = re.sub(r"_M\d+$", "", tok)
    return t.rstrip("_") or tok


def extract_mux_func(pin_name: str, net_name: str = "") -> str:
    """Pick a clean peripheral function token (PWM1_CH2 / UART1_TX / I2C0_SCL) matching net context."""
    toks = [t for t in _mux_tokens(pin_name) if not t.startswith("GPIO")]
    if not toks:
        return ""
    net_u = str(net_name or "").upper()

    def score(t: str) -> int:
        f = _clean_func_token(t)
        sc = 0
        if "HPD" in net_u and "HPD" in f:
            sc += 12
        if re.search(r"(PWM|DIM)", net_u) and f.startswith("PWM"):
            sc += 12
        if ("SCL" in net_u and "SCL" in f) or ("SDA" in net_u and "SDA" in f):
            sc += 12
        um = re.search(r"UART(\d+)", net_u)
        if um and f.startswith(f"UART{um.group(1)}_"):
            sc += 12
        elif "UART" in net_u and f.startswith("UART") and re.search(r"UART\d+_(TX|RX)", f):
            sc += 8
        if "I2C" in net_u and f.startswith("I2C"):
            sc += 10
        if "SPI" in net_u and (f.startswith("SPI") or f.startswith("SPIM")):
            sc += 8
        if re.search(r"SAI|I2S|HP_|AUDIO", net_u) and (f.startswith("SAI") or f.startswith("I2S")):
            sc += 8
        if "EDP" in net_u and f.startswith("EDP"):
            sc += 8
        if "HDMI" in net_u and f.startswith("HDMI"):
            sc += 6
        # Penalize RTSN/CTSN when net clearly wants TX/RX data lane
        if re.search(r"(TXD|_TX\b|_TX$|_RXD)", net_u) and "TX" in f and "RTS" not in f:
            sc += 4
        if re.search(r"(RXD|_RX\b|_RX$|_RXD)", net_u) and "RX" in f and "CTS" not in f:
            sc += 4
        return sc

    best = max(toks, key=lambda t: (score(t), -toks.index(t)))
    return _clean_func_token(best)


def extract_gpio_tag(pin_name: str, net_name: str = "") -> str | None:
    """Return clean GPIOx_Yz (never raw multi-mux pipe strings), falling back to clean mux func."""
    g = extract_gpio_number(pin_name, net_name)
    if g:
        return g
    f = extract_mux_func(pin_name, net_name)
    if f and len(f) <= 18:
        return f
    toks = _mux_tokens(pin_name)
    if toks:
        return _clean_func_token(toks[0])[:18]
    net_u = str(net_name or "").upper()
    m = re.search(r"(?<![A-Z0-9])(GPIO\d+|PWM\d+)(?![A-Z0-9])", net_u)
    return m.group(1) if m else None


def parse_res_ohm(val_str: str) -> float | None:
    """Parse resistor value strings like '10K-5%', '150K-1%', '0-5%', '22R', '2K2', '4.7K' into ohms."""
    v = str(val_str or "").strip().upper().replace("Ω", "R")
    if not v:
        return None
    # Take leading token before '-' or whitespace (drop tolerance like -5%)
    tok = re.split(r"[-\s]", v)[0]
    m = re.match(r"^(\d+(?:\.\d+)?)([KMR]?)R?$", tok)
    if m:
        mult = {"": 1.0, "R": 1.0, "K": 1e3, "M": 1e6}[m.group(2)]
        return float(m.group(1)) * mult
    m2 = re.match(r"^(\d+)([KMR])(\d+)$", tok)
    if m2:
        mult = {"R": 1.0, "K": 1e3, "M": 1e6}[m2.group(2)]
        return float(f"{m2.group(1)}.{m2.group(3)}") * mult
    m3 = re.match(r"^(\d+(?:\.\d+)?)$", tok)
    if m3:
        return float(m3.group(1))
    return None


def gpio_linux_number(gpio_tag: str) -> int | None:
    """Linux global GPIO number for Rockchip GPIOx_Yz (bank*32 + group*8 + pin)."""
    m = re.match(r"^GPIO(\d+)_([A-D])(\d+)$", str(gpio_tag or "").upper())
    if not m:
        return None
    return int(m.group(1)) * 32 + (ord(m.group(2)) - ord("A")) * 8 + int(m.group(3))


def clean_soc_pin_display(pin_name: str, net_name: str = "", prefer: str = "") -> str:
    """Short readable SoC pin label (EDP_TX_D0P / UART1_TX / GPIO2_B0) instead of raw --|_|_ mux soup."""
    pn = str(pin_name or "")
    if "|" not in pn:
        return pn[:22]
    toks = _mux_tokens(pn)
    g = extract_gpio_number(pn, net_name)
    pref = (prefer or "").upper()
    net_u = str(net_name or "").upper()
    for t in toks:
        tc = _clean_func_token(t)
        if pref == "EDP" and tc.startswith("EDP_"):
            return tc[:22]
        if pref == "HDMI" and tc.startswith("HDMI_"):
            return tc[:22]
        if pref == "DP" and tc.startswith("DP_TX_"):
            return tc[:22]
    f = extract_mux_func(pn, net_name)
    # Prefer clean non-GPIO mux function when it is specific (UART1_TX / PWM1_CH2 / I2C4_SDA)
    if f and re.search(r"(UART\d+_TX|UART\d+_RX|I2C\d+_SC|I2C\d+_SD|PWM\d+_CH|SAI\d+_|SPI\w+_MOSI|SPI\w+_MISO|EDP_TX|HDMI_TX)", f):
        return f[:22]
    if g:
        return g
    if f:
        return f[:22]
    return (toks[0][:22] if toks else pn[:18])


class SchematicAnalyzer:
    """Loads a schematic via universal-netlist MCP + netlist export and traces cross-page interface topologies."""

    def __init__(self, mcp: UniversalNetlistMCPClient, cache_dir: str | Path) -> None:
        self.mcp = mcp
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._boards: dict[str, dict[str, Any]] = {}
        # 进度回调：fn(percent: float, message: str)，由外层任务调度器设置
        self.progress_cb = None

    def _emit_progress(self, pct: float, message: str) -> None:
        cb = self.progress_cb
        if cb is None:
            return
        try:
            cb(pct, message)
        except Exception:
            pass

    def load_schematic(self, schematic_path: str) -> dict[str, Any]:
        p = Path(schematic_path).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Schematic file not found: {schematic_path}")

        key = str(p)
        stat = p.stat()
        fp = hashlib.sha256(f"{key}|{stat.st_size}|{stat.st_mtime_ns}".encode("utf-8")).hexdigest()[:20]
        if key in self._boards and self._boards[key].get("fingerprint") == fp:
            return self._boards[key]

        # 1. MCP call: list_pages
        self._emit_progress(6, "读取原理图页信息 (list_pages)…")
        pages_resp = self.mcp.call_tool("list_pages", {"schematic": key})
        pages_list = pages_resp.get("pages", [])

        # 2. MCP call: run_erc
        self._emit_progress(12, "执行电气规则检查 (run_erc)…")
        erc_resp = self.mcp.call_tool("run_erc", {"schematic": key})

        # 3. Full Universal Netlist JSON
        self._emit_progress(18, "导出完整网表（大文件时此步较慢）…")
        netlist = self.mcp.export_full_netlist(key)
        components: dict[str, dict[str, Any]] = {}
        for ref, comp in netlist.get("components", {}).items():
            c_copy = dict(comp)
            c_copy["value"] = fix_mojibake(comp.get("value", ""))
            c_copy["description"] = fix_mojibake(comp.get("description", ""))
            c_copy["manufacturer"] = fix_mojibake(comp.get("manufacturer", ""))
            components[ref] = c_copy
        nets: dict[str, dict[str, list[str]]] = {
            n: {r: list(ps) for r, ps in conns.items()}
            for n, conns in netlist.get("nets", {}).items()
        }

        # 4. Build or load cached page map (part -> page, symbol, notes, pinless symbol recovery)
        self._emit_progress(58, "整理元件与网络数据…")
        pagemap_file = self.cache_dir / f"{p.stem}.{fp}.pagemap.json"
        if pagemap_file.is_file():
            self._emit_progress(66, "载入页码映射缓存…")
            with open(pagemap_file, "r", encoding="utf-8") as f:
                pagemap = json.load(f)
        else:
            self._emit_progress(62, "逐页解析元件坐标与页码映射…")
            pagemap = self._build_pagemap(key, pages_list)
            with open(pagemap_file, "w", encoding="utf-8") as f:
                json.dump(pagemap, f, ensure_ascii=False)

        # Merge recovered pinless connectors (such as USB-C2 on page 29 USB-C) into components/nets
        synthetic_warnings: dict[str, dict[str, Any]] = {}
        for ref, rec in pagemap.get("pinless_connectors", {}).items():
            if ref not in components or not components[ref].get("pins"):
                pins_dict = {}
                for idx, item in enumerate(rec.get("recovered_pins", []), start=1):
                    pin_id = item["pin"]
                    net_raw = item["net"]
                    # Match case-insensitively against netlist nets
                    matched_net = net_raw
                    if matched_net not in nets and matched_net.upper() in nets:
                        matched_net = matched_net.upper()
                    pins_dict[pin_id] = {
                        "name": item.get("label", pin_id),
                        "net": matched_net,
                        "type": "passive",
                        "virtual_recovered": True,
                    }
                    nets.setdefault(matched_net, {}).setdefault(ref, [])
                    if pin_id not in nets[matched_net][ref]:
                        nets[matched_net][ref].append(pin_id)

                components[ref] = {
                    "value": rec.get("symbol", "").replace(".Normal", ""),
                    "description": f"Recovered from schematic symbol {rec.get('symbol')} (0 netlist pins)",
                    "pins": pins_dict,
                    "virtual_pinless_symbol": True,
                }
                synthetic_warnings[ref] = {
                    "code": "symbol.no_netlist_pins",
                    "severity": "error",
                    "title": f"封装/网表引脚缺失: {ref} 符号无有效网表引脚 (pins=0)",
                    "detail": f"{ref} ({rec.get('symbol')}) 在原理图 {rec.get('page')} 中走线停留在符号边界，未生成 PCB 网表连接，已通过几何坐标自动恢复 {len(pins_dict)} 个虚拟引脚供链路查看。",
                    "targetRef": ref,
                }

        # 5. Identify main SoC & PMIC
        self._emit_progress(85, "识别主控 SoC 与 PMIC…")
        soc_ref, pmic_refs = self._identify_soc_and_pmics(components, pagemap)

        # 6. Classify all components
        self._emit_progress(87, "分类元件角色…")
        roles = {
            ref: self._classify_component(ref, comp, soc_ref, pmic_refs, pagemap)
            for ref, comp in components.items()
        }

        # 7. Discover all external interfaces
        self._emit_progress(89, "识别对外接口并追踪跨页链路…")
        board = {
            "path": key,
            "filename": p.name,
            "fingerprint": fp,
            "pageCount": len(pages_list),
            "pages": pages_list,
            "components": components,
            "nets": nets,
            "pagemap": pagemap,
            "erc": erc_resp,
            "syntheticWarnings": synthetic_warnings,
            "socRef": soc_ref,
            "pmicRefs": pmic_refs,
            "roles": roles,
        }
        board["interfaces"] = self._discover_interfaces(board)
        self._boards[key] = board
        self._emit_progress(99, "整理输出结果…")
        return board

    def _build_pagemap(self, schematic_path: str, pages_list: list[dict[str, Any]]) -> dict[str, Any]:
        part_pages: dict[str, list[dict[str, Any]]] = defaultdict(list)
        page_notes: dict[str, list[str]] = {}
        pinless_connectors: dict[str, dict[str, Any]] = {}

        active_pages = [
            pg for pg in pages_list
            if (pg.get("page") or pg.get("name") or "")
            and not (pg.get("parts", 0) == 0 and pg.get("nets", 0) == 0)
        ]
        for pg_index, pg in enumerate(active_pages, start=1):
            pg_name = pg.get("page") or pg.get("name") or ""
            self._emit_progress(
                62 + 20.0 * (pg_index - 1) / max(1, len(active_pages)),
                f"解析原理图页 {pg_index}/{len(active_pages)}：{pg_name}",
            )

            all_parts = []
            all_wires = []
            all_notes = []
            offset = 0
            while True:
                args: dict[str, Any] = {"schematic": schematic_path, "page": pg_name}
                if offset:
                    args["offset"] = offset
                resp = self.mcp.call_tool("query_page", args)
                if "error" in resp:
                    break
                all_parts.extend(resp.get("parts", []))
                all_wires.extend(resp.get("wires", []))
                all_notes.extend(resp.get("text_notes", []))
                nxt = resp.get("next_offset")
                if not nxt:
                    break
                offset = nxt

            pnum = pg.get("page_number") or 0
            ptitle = fix_mojibake(pg.get("title", ""))
            short_pg = self._short_page_code(pg_name, pnum)
            page_notes[pg_name] = [fix_mojibake(n.get("text", "")).strip() for n in all_notes if n.get("text")]

            for pt in all_parts:
                ref = pt.get("refdes", "")
                if not ref:
                    continue
                sym = pt.get("symbol", "")
                part_pages[ref].append({
                    "page": pg_name,
                    "pageCode": short_pg,
                    "pageNumber": pnum,
                    "title": ptitle,
                    "symbol": sym,
                })
                # Check for pin-less connector symbols (e.g., USB-C2)
                if len(pt.get("pins", [])) == 0 and pt.get("box"):
                    u = f"{ref} {sym}".upper()
                    if any(k in u for k in ["USB", "TYPE_C", "TYPE-C", "HDMI", "DP", "EDP", "CONN", "JACK", "RJ45", "FPC", "SIM", "SD"]):
                        recovered = self._recover_box_wires(pt["box"], all_wires)
                        if recovered:
                            pinless_connectors[ref] = {
                                "refdes": ref,
                                "symbol": sym,
                                "page": pg_name,
                                "pageCode": short_pg,
                                "box": pt["box"],
                                "recovered_pins": recovered,
                            }

        return {
            "part_pages": dict(part_pages),
            "page_notes": page_notes,
            "pinless_connectors": pinless_connectors,
        }

    @staticmethod
    def _short_page_code(pg_name: str, pnum: int) -> str:
        m = re.match(r"^(\d{1,2})\b", pg_name.strip())
        if m:
            return f"P{int(m.group(1)):02d}"
        if pnum:
            return f"P{int(pnum):02d}"
        return pg_name[:6]

    @staticmethod
    def _recover_box_wires(box: list[int], wires: list[dict[str, Any]]) -> list[dict[str, str]]:
        if len(box) != 4:
            return []
        bx1, by1, bx2, by2 = box
        tol = 100
        hits: list[tuple[int, int, str]] = []
        for w in wires:
            net = w.get("net")
            if not net or w.get("bus"):
                continue
            x1, y1, x2, y2 = w.get("x1", 0), w.get("y1", 0), w.get("x2", 0), w.get("y2", 0)
            p1_in = (bx1 - tol <= x1 <= bx2 + tol) and (by1 - tol <= y1 <= by2 + tol)
            p2_in = (bx1 - tol <= x2 <= bx2 + tol) and (by1 - tol <= y2 <= by2 + tol)
            # Wire endpoint landing on symbol edge while other end goes outside
            if p1_in and not p2_in:
                hits.append((y1, x1, net))
            elif p2_in and not p1_in:
                hits.append((y2, x2, net))

        hits.sort()
        seen_nets: dict[str, int] = {}
        recovered = []
        for idx, (y, x, net) in enumerate(hits, start=1):
            # Collapse duplicate shield/ground segments beyond 2, keep signal pins unique by net or coordinate
            if is_ground_net(net):
                if seen_nets.get(net, 0) >= 1:
                    continue
            elif seen_nets.get(net, 0) >= 1 and "VBUS" not in net.upper():
                continue
            seen_nets[net] = seen_nets.get(net, 0) + 1
            # Extract nice pin label if net contains A2/B11/CC1/VBUS etc.
            m = re.search(r"_([AB]\d{1,2})_", net, re.IGNORECASE)
            pin_code = m.group(1).upper() if m else f"W{len(recovered)+1}"
            if pin_code in {r["pin"] for r in recovered}:
                pin_code = f"{pin_code}_{len(recovered)+1}"
            recovered.append({"pin": pin_code, "net": net, "label": net})
        return recovered

    def _identify_soc_and_pmics(
        self, components: dict[str, dict[str, Any]], pagemap: dict[str, Any]
    ) -> tuple[str | None, list[str]]:
        best_soc = None
        best_score = -1
        pmics: list[str] = []

        for ref, comp in components.items():
            pins = comp.get("pins", {})
            npins = len(pins)
            if npins < 40:
                continue
            desc = (comp.get("description") or "").upper()
            val = (comp.get("value") or "").upper()
            if any(k in desc or k in val for k in ["LPDDR", "DDR4", "DDR5", "SDRAM", "EMMC", "NAND", "UFS", "CONN", "FPC"]):
                continue
            if "PMIC" in desc or "MT6365" in val or "MT6319" in val or "RK806" in val or "RK809" in val:
                pmics.append(ref)
                continue

            gpio_cnt = sum(1 for p in pins.values() if "GPIO" in str(p.get("name", "")).upper())
            bus_cnt = sum(
                1 for p in pins.values()
                if any(k in str(p.get("name", "")).upper() for k in ["UART", "SCL", "SDA", "USB", "DSI", "CSI", "PCIE", "RGMII", "GBE"])
            )
            score = npins + gpio_cnt * 15 + bus_cnt * 5
            if score > best_score:
                best_score = score
                best_soc = ref

        return best_soc, pmics

    def _classify_component(
        self,
        ref: str,
        comp: dict[str, Any],
        soc_ref: str | None,
        pmic_refs: list[str],
        pagemap: dict[str, Any],
    ) -> str:
        if ref == soc_ref:
            return "soc"
        if ref in pmic_refs:
            return "pmic"

        val = (comp.get("value") or "").upper()
        desc = (comp.get("description") or "").upper()
        pins = comp.get("pins", {})
        npins = len(pins)
        pg_infos = pagemap.get("part_pages", {}).get(ref, [])
        syms = " ".join(p.get("symbol", "") for p in pg_infos).upper()
        u_all = f"{ref} {val} {desc} {syms}".upper()

        m = re.match(r"^[A-Za-z_]+", ref)
        pfx = (m.group(0) if m else ref).upper()

        if "TESTPOINT" in u_all or "TESTPONT" in u_all or pfx in {"TP", "JTCK", "JTDI", "JTDO", "JTMS", "JTRST"}:
            return "testpoint"
        if pfx in {"MH", "FD"} or any(k in u_all for k in ["HEATSINK", "THERMALPAD", "FIDUCIAL", "MOUNT"]):
            return "mechanical"
        if "COPER_" in val or "VIRTUAL_COPPER_SHORT" in syms or "VIRTUAL,SHORT" in desc or pfx in {"SH", "CP"}:
            return "short"
        if pfx in {"X", "Y", "TX"} and ("MHZ" in val or "KHZ" in val or "CRYSTAL" in desc):
            return "crystal"
        if pfx == "CHK" or "CHOCK" in syms or ("CHOKE" in desc and npins == 4):
            return "cm_choke"
        if pfx in {"FU", "F"} or "FUSE" in u_all:
            return "fuse"
        if pfx in {"FB", "BEAD"} or "BEAD" in desc:
            return "bead"

        # ESD / TVS array vs discrete diode (never misclassify multi-pin RS232/transceiver ICs whose description mentions "+/-15KV ESD")
        is_ic_transceiver = any(k in desc for k in ["IC,BUFFER", "IC,BRIDGE", "IC,LAN", "IC,HUB", "IC,TOUCH", "IC,CTRL", "TRANSCEIVER"]) or npins > 10
        if not is_ic_transceiver and any(k in u_all for k in ["D2550", "D8150", "ESD53", "AOZ88", "AOZ89", "USBLC", "TPD4E", "RCLAMP"]):
            return "esd_array"
        if not is_ic_transceiver and ("DIODE,TVS" in desc or any(k in val for k in ["TVS", "PDWL", "SSCT", "ASM15", "JEB03"])):
            return "esd_diode" if npins <= 3 else "esd_array"

        # Connectors / Jacks / Sockets / Headers / FPCs
        is_conn_kw = any(
            k in desc or k in syms
            for k in ["CONN", "JACK", "SOCKET", "HEADER", "WAFER", "FPC_", "FPC30", "FPC10", "RJ45", "RJ11", "MDP_", "USB31_TYPE_C", "AUDIO_JACK", "DC JACK"]
        )
        if comp.get("virtual_pinless_symbol") or is_conn_kw or pfx in {"J", "CN", "CON", "USB", "LAN", "COM", "EDP", "MINIDP", "CASH", "CAMERA", "MSR", "JTX", "JRX"}:
            if pfx not in {"U", "PU", "TU", "AU"} and "TRAN_1000M" not in val:
                return "connector"
        if "BUTTON_SWITCH" in desc or pfx == "SW" or ref.startswith("PWRON"):
            return "switch"
        if "DIODE,LED" in desc or ref.endswith("_LED"):
            return "led"

        # 2-pin passives
        if npins == 2:
            if pfx in {"C", "PC", "TC", "AC", "LC", "CA"} or "CAPACIT" in desc:
                return "cap"
            if pfx in {"R", "PR", "TR", "AR", "LR", "SR", "NTC"} or "RESISTOR" in desc:
                return "res"
            if pfx in {"L", "PL"} or "INDUCTOR" in desc:
                return "ind"
            if pfx in {"D", "PD", "TD"} or "SCHOTTKY" in u_all or "DIODE" in u_all:
                return "diode"

        # MOSFET / BJT
        if pfx in {"Q", "PQ", "SQ"} or "MOSFET" in desc or "MOS_" in syms:
            return "mosfet"

        # Power switches / LDOs / Buck / Boost Regulators
        if any(
            k in u_all
            for k in [
                "IC,SWITCH", "IC,LDO", "IC,PWM", "GS7632", "GS7150", "SGM2526",
                "TPS55340", "SM8103", "SM8082", "SY6280", "SY8113", "MP3302",
                "RS1562", "UP8801", "GS9238", "RT9742", "TL431", "MMTL431",
            ]
        ):
            return "regulator"

        # Transformer / Magnetics
        if "TRANSFORMER" in desc or "TRAN_1000M" in val:
            return "transformer"

        if npins >= 4:
            return "bridge_ic"
        return "other"

    def _discover_interfaces(self, board: dict[str, Any]) -> list[dict[str, Any]]:
        comps = board["components"]
        roles = board["roles"]
        pagemap = board["pagemap"]

        # Group tightly-coupled twin interfaces (e.g. Touch JTX + JRX, Audio Lineout1 + SPEAK_L1 + MIC_Header, Front Panel PWRBT + SYS_RST + AUTO_ON1)
        grouped_Connector_sets: list[dict[str, Any]] = []
        handled: set[str] = set()

        # Touch twin FPCs (JTX + JRX)
        if "JTX" in comps and "JRX" in comps:
            handled.update({"JTX", "JRX"})
            grouped_Connector_sets.append({
                "id": "TOUCH_JTX_JRX",
                "refs": ["JTX", "JRX"],
                "category": "touch",
                "icon": "touch",
                "name": "电容触摸屏接口 (Touch)",
                "badgeSub": "JTX/JRX · 双 51-Pin FPC",
                "priority": 75,
            })

        # Audio connectors on same page
        audio_refs = [r for r in ["Lineout1", "SPEAK_L1", "MIC_Header", "J1"] if r in comps and self._page_of(r, pagemap).upper().find("AUDIO") >= 0]
        if len(audio_refs) >= 2:
            handled.update(audio_refs)
            grouped_Connector_sets.append({
                "id": "AUDIO_IO",
                "refs": audio_refs,
                "category": "audio",
                "icon": "audio",
                "name": "音频接口组 (耳机/喇叭/MIC)",
                "badgeSub": f"{'/'.join(audio_refs[:3])} · Audio",
                "priority": 60,
            })

        # Front panel headers/switches
        fp_refs = [r for r in comps if roles.get(r) in {"connector", "switch", "led"} and "FRONT PANEL" in self._page_of(r, pagemap).upper()]
        if len(fp_refs) >= 2:
            handled.update(fp_refs)
            grouped_Connector_sets.append({
                "id": "FRONT_PANEL",
                "refs": sorted(fp_refs),
                "category": "gpio",
                "icon": "panel",
                "name": "前面板按键/指示灯接口",
                "badgeSub": f"PWRBT/SYS_RST · {len(fp_refs)} 器件",
                "priority": 45,
            })

        # RF 天线插座不按物理天线逐个暴露，而是归并到其实际服务的无线功能模块
        # (如 ANT1/ANT2 -> WiFi/蓝牙模块、GPS_ANT -> GPS 定位模块、NFC_ANT -> NFC 控制器)，
        # 便于用户围绕原理图调试目标（主控链路 + 控制脚 + 射频前端）查看。
        rf_ant_refs = [
            r for r, comp in sorted(comps.items())
            if r not in handled and roles.get(r) == "connector" and self._is_rf_antenna_connector(r, comp)
        ]
        ant_to_module: dict[str, str | None] = {}
        module_groups: dict[str, list[str]] = {}
        for aref in rf_ant_refs:
            mref = self._resolve_antenna_module(board, aref)
            ant_to_module[aref] = mref
            if mref:
                module_groups.setdefault(mref, []).append(aref)

        existing_ids = {g["id"] for g in grouped_Connector_sets}
        for mref in sorted(module_groups.keys()):
            ant_list = sorted(module_groups[mref], key=lambda r: pin_sort_key(r))
            handled.update(ant_list)
            meta = self._describe_wireless_module(board, mref, ant_list)
            base_id = meta["id"]
            if meta["id"] in existing_ids or meta["id"] in comps:
                meta["id"] = f"{base_id}_{mref}"
            existing_ids.add(meta["id"])
            grouped_Connector_sets.append(meta)

        for ref, comp in sorted(comps.items()):
            if ref in handled or roles.get(ref) != "connector":
                continue
            # Skip internal JTAG / SW-JTAG / RTC battery 2-pin if minor, or keep real external interfaces
            u = f"{ref} {comp.get('value','')} {comp.get('description','')} {self._page_of(ref, pagemap)}".upper()
            if any(skip_k in u for skip_k in ["SW-JTAG", "TESTPOINT", "BATTERY"]) or ref in {"RTC1"}:
                continue
            # Skip minor RF U.FL coaxial sockets unless user wants RF; keep primary interfaces prominent and RF at bottom
            meta = self._describe_single_connector(ref, comp, pagemap, board)
            grouped_Connector_sets.append(meta)

        # Pre-compute lightweight ERC count & page info for each discovered interface
        results: list[dict[str, Any]] = []
        for item in grouped_Connector_sets:
            trace = self._trace_interface_internal(board, item)
            erc_issues = trace["ercIssues"]
            err_cnt = sum(1 for e in erc_issues if e["severity"] == "error")
            warn_cnt = sum(1 for e in erc_issues if e["severity"] == "warning")
            results.append({
                "id": item["id"],
                "refs": item["refs"],
                "name": item["name"],
                "subtitle": item["badgeSub"],
                "category": item["category"],
                "icon": item["icon"],
                "page": trace["connector"]["pageName"],
                "pageCode": trace["connector"]["pageCode"],
                "pagesCrossed": trace["pagesCrossed"],
                "pinCount": sum(len(comps[r].get("pins", {})) for r in item["refs"] if r in comps),
                "errorCount": err_cnt,
                "warningCount": warn_cnt,
                "issueCount": err_cnt + warn_cnt,
                "gpioCount": len(trace["gpioSummary"]),
                "priority": item["priority"],
                **({"moduleRef": item["moduleRef"], "antRefs": item["antRefs"], "badgeLabel": item["badgeLabel"]} if item.get("moduleRef") else {}),
                "_cachedTrace": trace,
            })

        results.sort(key=lambda x: (-x["priority"], x["id"]))
        return results

    @staticmethod
    def _page_of(ref: str, pagemap: dict[str, Any]) -> str:
        infos = pagemap.get("part_pages", {}).get(ref, [])
        return infos[0]["page"] if infos else ""

    @staticmethod
    def _page_code_of(ref: str, pagemap: dict[str, Any]) -> str:
        infos = pagemap.get("part_pages", {}).get(ref, [])
        return infos[0]["pageCode"] if infos else "P??"

    @staticmethod
    def _is_rf_antenna_connector(ref: str, comp: dict[str, Any]) -> bool:
        u = (ref or "").upper()
        return bool(re.search(r"(^|_)ANT\d*$|^ANT\d*$", u) or "NFC_ANT" in u)

    @staticmethod
    def _is_rf_passive_block(ref: str, comps: dict[str, Any]) -> bool:
        v = (comps.get(ref, {}).get("value") or "").upper()
        d = (comps.get(ref, {}).get("description") or "").upper()
        return bool(re.search(r"\bDPX\d|SAW\b|SAW /|BAW\b|DIPLEX|DUPLEX|LPF\b|BPF\b|BAND.?PASS", v + " " + d))

    def _rf_feed_paths_to_module(
        self, board: dict[str, Any], module_ref: str | None, ant_refs: list[str], max_per_ant: int = 8
    ) -> dict[str, Any]:
        """从天线插座网络出发，只跨 2 端无源器件与无源射频滤波器（双工器/SAW），寻找通往目标模块 IC 的最短射频通路。

        不跨越电源轨/大扇出网络，避免沿偏置电感误入供电总线；也不把无源射频滤波器当作主控桥片画成转换芯片。
        """
        comps = board["components"]
        nets = board["nets"]
        roles = board["roles"]

        # module_candidates: module_ref -> set(module pin numbers)
        module_hits: dict[str, set[str]] = defaultdict(set)
        # per-antenna shortest paths: (aref, module_pin) -> dict
        best_paths: dict[tuple[str, str], dict[str, Any]] = {}

        for aref in ant_refs:
            apins = comps.get(aref, {}).get("pins", {})
            start_nets: dict[str, list[str]] = {}
            for pn, pi in sorted(apins.items(), key=lambda x: pin_sort_key(x[0])):
                net = pi.get("net", "NC")
                if not net or net == "NC" or is_ground_net(net):
                    continue
                start_nets.setdefault(net, []).append(pn)

            for start_net, a_pins_list in sorted(start_nets.items()):
                # state: (cur_net, via_refs_tuple, passive_list, filter_list, hops)
                q: deque = deque([(start_net, (), [], [], 0)])
                min_hops_seen: dict[str, int] = {start_net: 0}
                found_for_ant: dict[str, dict[str, Any]] = {}
                while q:
                    cur_net, via_tuple, pass_list, filt_list, hops = q.popleft()
                    if hops > 10 or len(via_tuple) > 14:
                        continue
                    if min_hops_seen.get(cur_net, 99) < hops:
                        continue

                    # Record hits on module IC or candidate active bridge ICs
                    for r, pins_on_net in nets.get(cur_net, {}).items():
                        if r in ant_refs:
                            continue
                        r_role = roles.get(r)
                        r_pins = comps.get(r, {}).get("pins", {})
                        is_target = (module_ref is not None and r == module_ref)
                        is_cand = (
                            module_ref is None
                            and r_role == "bridge_ic"
                            and len(r_pins) >= 8
                            and not self._is_rf_passive_block(r, comps)
                        )
                        if is_target or is_cand:
                            for mpn in pins_on_net:
                                if module_ref is not None and is_target:
                                    if mpn in found_for_ant:
                                        continue
                                    entry = {
                                        "antRef": aref,
                                        "antPins": list(a_pins_list),
                                        "antNet": start_net,
                                        "modulePin": mpn,
                                        "modulePinName": r_pins.get(mpn, {}).get("name", mpn),
                                        "chipNet": cur_net,
                                        "passives": list(pass_list),
                                        "rfFilters": list(filt_list),
                                        "hops": hops,
                                    }
                                    found_for_ant[mpn] = entry
                                    key = (aref, mpn)
                                    if key not in best_paths:
                                        best_paths[key] = entry
                                elif module_ref is None and is_cand:
                                    module_hits[r].add(mpn)
                    if module_ref is not None and len(found_for_ant) >= max_per_ant:
                        break

                    for r, rpins in nets.get(cur_net, {}).items():
                        if r in ant_refs or r == board.get("socRef") or r in via_tuple:
                            continue
                        r_role = roles.get(r)
                        c_pins = comps.get(r, {}).get("pins", {})
                        if r_role in {"cap", "res", "bead", "ind", "short"} and len(c_pins) == 2:
                            if r_role in {"res", "cap"} and self._is_pullup_resistor_to_rail(r, cur_net, comps, nets):
                                continue
                            for op, oinfo in c_pins.items():
                                onet = oinfo.get("net", "")
                                if not onet or onet in (cur_net,) or is_ground_net(onet) or onet == "NC":
                                    continue
                                deg = sum(len(v) for v in nets.get(onet, {}).values())
                                if is_any_power_net(onet, deg) or is_global_power_rail(onet, deg) or deg > 60:
                                    continue
                                if min_hops_seen.get(onet, 99) < hops + 1:
                                    continue
                                min_hops_seen[onet] = min(min_hops_seen.get(onet, 99), hops + 1)
                                q.append((onet, via_tuple + (r,), pass_list + [{
                                    "refdes": r, "kind": r_role, "value": comps[r].get("value", ""),
                                }], filt_list, hops + 1))
                        elif self._is_rf_passive_block(r, comps) and r_role not in {"regulator", "soc"}:
                            if len(filt_list) >= 4:
                                continue
                            for op, oinfo in c_pins.items():
                                onet = oinfo.get("net", "")
                                if not onet or onet == cur_net or is_ground_net(onet) or onet == "NC":
                                    continue
                                deg = sum(len(v) for v in nets.get(onet, {}).values())
                                if is_any_power_net(onet, deg) or is_global_power_rail(onet, deg) or deg > 60:
                                    continue
                                if min_hops_seen.get(onet, 99) < hops + 1:
                                    continue
                                min_hops_seen[onet] = min(min_hops_seen.get(onet, 99), hops + 1)
                                q.append((onet, via_tuple + (r,), pass_list, filt_list + [r], hops + 1))

        return {"moduleHits": module_hits, "paths": best_paths}

    def _resolve_antenna_module(self, board: dict[str, Any], aref: str) -> str | None:
        comps = board["components"]
        pagemap = board["pagemap"]
        res = self._rf_feed_paths_to_module(board, None, [aref])
        hits: dict[str, set[str]] = res["moduleHits"]
        if not hits:
            # 退而按同页连接关系寻找无线主芯片（例如天线网络命名独立、中间跨接特殊器件）
            page = self._page_of(aref, pagemap).upper()
            cand_same_page = [
                r for r, c in comps.items()
                if board["roles"].get(r) == "bridge_ic" and len(c.get("pins", {})) >= 12
                and self._page_of(r, pagemap).upper() == page
                and not self._is_rf_passive_block(r, comps)
            ]
            if len(cand_same_page) == 1:
                return cand_same_page[0]
            return None
        ant_page = self._page_of(aref, pagemap).upper()
        best_ref = sorted(
            hits.keys(),
            key=lambda r: (
                0 if self._page_of(r, pagemap).upper() == ant_page else 1,
                -len(hits[r]),
                r,
            ),
        )[0]
        return best_ref

    def _describe_wireless_module(self, board: dict[str, Any], module_ref: str, ant_list: list[str]) -> dict[str, Any]:
        comps = board["components"]
        nets = board["nets"]
        comp = comps.get(module_ref, {})
        val = comp.get("value") or module_ref
        part_short = val.split("/")[0].strip() or val
        pg = self._page_of(module_ref, board["pagemap"])
        pin_nets = " ".join(str(pi.get("net") or "") + " " + str(pi.get("name") or "") for pi in comp.get("pins", {}).values())
        hay = f"{val} {comp.get('description', '')} {pg} {pin_nets}".upper()

        if re.search(r"\bNFC\b|NFC-|PN7220|PN7150|PN532|MFRC|ST25R|CLRC663", hay):
            func = "nfc"
            category, icon, base_id = "nfc", "nfc", "NFC"
            name = f"NFC 近场通信 ({part_short})"
            badge_sub = f"{'/'.join(ant_list)} 线圈 · {module_ref} · I2C/中断"
            badge_label = "NFC/I2C"
            priority = 63
            role_badge = "NFC 近场通信控制器"
        elif re.search(r"\bGPS\b|GNSS|BEIDOU|LC79|LC76|LC86|NEO-|\bPPS\b", hay):
            func = "gps"
            category, icon, base_id = "gps", "gps", "GPS"
            name = f"GPS 定位 ({part_short})"
            badge_sub = f"{ '/'.join(ant_list) } 天线 · {module_ref} · UART/PPS"
            badge_label = "GNSS"
            priority = 66
            role_badge = "GNSS 卫星定位模块"
        elif re.search(r"WIFI|WF_BT|WLAN|MT663|MT79\d|MT76\d|BCM43|CYW|RTL8\d\d|CONN_WF|CONN_BT|\bWCN\b|BLUETOOTH", hay):
            func = "wifi_bt"
            category, icon, base_id = "wifi", "wifi", "WIFI_BT"
            name = f"WiFi / 蓝牙 ({part_short})"
            badge_sub = f"{'/'.join(ant_list)} 天线 · {module_ref} · 主控+射频"
            badge_label = "WiFi/BT"
            priority = 74
            role_badge = "WiFi / 蓝牙无线模块"
        else:
            func = "rf"
            category, icon, base_id = "rf", "rf", f"RFMOD_{module_ref}"
            name = f"无线射频模块 ({part_short})"
            badge_sub = f"{'/'.join(ant_list)} 天线 · {module_ref} · 射频前端"
            badge_label = "RF模块"
            priority = 40
            role_badge = "无线射频模块"

        return {
            "id": base_id,
            "refs": list(ant_list),
            "category": category,
            "icon": icon,
            "name": name,
            "badgeSub": badge_sub,
            "priority": priority,
            "moduleRef": module_ref,
            "antRefs": list(ant_list),
            "funcKind": func,
            "badgeLabel": badge_label,
            "roleBadge": role_badge,
        }

    def _trace_wireless_module_internal(self, board: dict[str, Any], iface_meta: dict[str, Any]) -> dict[str, Any]:
        comps = board["components"]
        nets = board["nets"]
        roles = board["roles"]
        pagemap = board["pagemap"]
        soc_ref = board["socRef"]

        module_ref = str(iface_meta["moduleRef"])
        ant_refs = list(iface_meta.get("antRefs") or iface_meta["refs"])
        visited_pages: set[str] = set()
        for r in ant_refs + [module_ref]:
            pc = self._page_code_of(r, pagemap)
            if pc != "P??":
                visited_pages.add(pc)

        lanes: list[dict[str, Any]] = []
        middle_chips: dict[str, dict[str, Any]] = {}
        esd_blocks: dict[str, dict[str, Any]] = {}
        gpio_summary: list[dict[str, Any]] = []
        seen_gpios: set[str] = set()
        erc_issues: list[dict[str, Any]] = []
        seen_erc_keys: set[str] = set()
        shield_nets: set[str] = set()
        nc_pins: list[str] = []

        def add_erc(code: str, severity: str, title: str, detail: str, target_ref: str = "", target_net: str = "", lane_id: str = "") -> None:
            k = f"{code}|{target_ref}|{target_net}|{title}"
            if k not in seen_erc_keys:
                seen_erc_keys.add(k)
                erc_issues.append({
                    "id": f"erc_{len(erc_issues)+1}",
                    "code": code,
                    "severity": severity,
                    "title": title,
                    "detail": detail,
                    "targetRef": target_ref,
                    "targetNet": target_net,
                    "laneId": lane_id,
                })

        self._register_middle_chip(middle_chips, module_ref, comps, roles, pagemap, visited_pages)
        if iface_meta.get("roleBadge"):
            middle_chips[module_ref]["roleBadge"] = iface_meta["roleBadge"]

        # 1) 射频/天线馈电下行链路：模块 RF 引脚 -> 匹配网络 -> 天线插座（画布右侧）
        rf_res = self._rf_feed_paths_to_module(board, module_ref, ant_refs)
        rf_paths = rf_res["paths"]
        rf_module_pins: set[str] = set()
        sorted_keys = sorted(rf_paths.keys(), key=lambda k: (ant_refs.index(k[0]) if k[0] in ant_refs else 99, pin_sort_key(k[1])))
        for aref, mpn in sorted_keys:
            entry = rf_paths[(aref, mpn)]
            rf_module_pins.add(mpn)
            lane_id = f"lane_rf_{len(lanes)+1}"
            ant_net = entry["antNet"]
            self._collect_esd_on_net(ant_net, lane_id, comps, nets, roles, esd_blocks, add_erc)
            # 天线端 GND/NC 统计
            for a in ant_refs:
                for pn, pi in comps.get(a, {}).get("pins", {}).items():
                    n0 = pi.get("net", "NC")
                    if n0 == "NC":
                        if f"{a}.{pn}" not in nc_pins:
                            nc_pins.append(f"{a}.{pn}")
                    elif is_ground_net(n0):
                        shield_nets.add(n0)

            pin_label = self._format_pin_range(aref, entry["antPins"])
            lanes.append({
                "id": lane_id,
                "category": "rf",
                "subType": "rf_feed",
                "color": "amber",
                "polarity": None,
                "connRef": aref,
                "connPinLabel": pin_label,
                "connSignal": ant_net,
                "netRight": ant_net,
                "netLeft": entry["chipNet"],
                "bridgeRef": module_ref,
                "bridgeRightPin": f"Pin {mpn} ({entry['modulePinName']})",
                "socPin": None,
                "socSignal": None,
                "inlinePassives": entry["passives"],
                "rfFilterRefs": entry["rfFilters"],
                "regulator": None,
                "shifter": None,
                "gpioPill": None,
                "errors": [],
            })

        # 2) 主控侧上行链路：模块主控/通信/控制/供电脚 -> SoC / 电源调节器
        all_up_lanes, _new_bridges = self._trace_bridge_upstream(
            module_ref, {module_ref}, set(ant_refs), board, visited_pages, middle_chips,
            esd_blocks, gpio_summary, seen_gpios, add_erc, None,
        )
        upstream_lanes: list[dict[str, Any]] = []
        for ln in all_up_lanes:
            m = re.match(r"Pin\s+(\S+)\s*\(", ln.get("bridgeLeftPin") or "")
            lpin = m.group(1) if m else ""
            # 射频天线馈电相关引脚已在右侧天线链路呈现，不重复画到 SoC 左侧
            if lpin in rf_module_pins:
                continue
            # 无源射频滤波器不作为上游桥片串入无线主控链路
            ub = ln.get("upstreamBridge")
            if ub and self._is_rf_passive_block(ub.get("refdes", ""), comps):
                continue
            upstream_lanes.append(ln)

        self._enrich_middle_chips(
            middle_chips, lanes, upstream_lanes, board, ant_refs, visited_pages, gpio_summary, seen_gpios, add_erc
        )

        involved_refs = set(ant_refs) | {module_ref} | set(middle_chips.keys()) | set(esd_blocks.keys())
        for ln in lanes + upstream_lanes:
            for pas in ln.get("inlinePassives", []):
                involved_refs.add(pas["refdes"])
            involved_refs.update(ln.get("rfFilterRefs") or [])
            if ln.get("regulator"):
                involved_refs.add(ln["regulator"]["refdes"])
            if ln.get("shifter"):
                for sr in ln["shifter"].get("refs", []):
                    involved_refs.add(sr)

        self._check_erc_and_domain_rules(
            iface_meta, involved_refs, lanes, upstream_lanes, esd_blocks, board, add_erc
        )

        if soc_ref:
            soc_pc = self._page_code_of(soc_ref, pagemap)
            if soc_pc != "P??":
                visited_pages.add(soc_pc)

        sorted_pages = sorted(visited_pages, key=lambda x: (int(x[1:]) if x[1:].isdigit() else 99, x))
        soc_comp = comps.get(soc_ref, {}) if soc_ref else {}
        soc_pages = sorted({p["pageCode"] for p in pagemap.get("part_pages", {}).get(soc_ref or "", [])})
        conn_primary = ant_refs[0]
        conn_pg_info = (pagemap.get("part_pages", {}).get(conn_primary) or [{}])[0]

        self._finalize_lane_metadata(board, iface_meta, lanes, upstream_lanes, gpio_summary)

        ant_vals = sorted({(comps[a].get("value") or "") for a in ant_refs if comps.get(a, {}).get("value")})
        ant_word = "NFC 天线线圈" if iface_meta.get("funcKind") == "nfc" else ("双射频天线" if len(ant_refs) > 1 else "射频天线")
        title_right = f"{'/'.join(ant_refs)} · {ant_word}" if len(ant_refs) <= 2 else f"{ant_refs[0]}+{len(ant_refs)-1} · {ant_word}"

        # 汇总说明（info 级，不干扰错误/告警计数）
        add_erc(
            "wireless.antenna_functional_group",
            "info",
            f"天线已按无线功能归并：{'/'.join(ant_refs)} → {iface_meta['name']}",
            f"天线插座 {'、'.join(ant_refs)} 并非独立对外总线接口，其射频链路均汇入主控无线模块 {module_ref} ({comps.get(module_ref, {}).get('value', '')})。画布左侧呈现该模块与 {soc_ref or 'SoC'} 的通信/控制/供电链路（BSP 调试主战场），右侧呈现射频馈电匹配网络至天线座。",
            target_ref=module_ref,
        )

        result = {
            "interfaceId": iface_meta["id"],
            "title": iface_meta["name"],
            "subtitle": iface_meta["badgeSub"],
            "category": iface_meta["category"],
            "moduleRef": module_ref,
            "pagesCrossed": sorted_pages,
            "soc": {
                "refdes": soc_ref or "SOC",
                "partName": soc_comp.get("value") or "Main SoC",
                "title": f"{soc_ref} · {soc_comp.get('value', 'SoC')} (SoC)" if soc_ref else "SoC 主处理器",
                "subtitle": f"主处理器 · {', '.join(soc_pages[:3]) or 'Page 05'}",
            },
            "connector": {
                "refdes": "/".join(ant_refs),
                "partName": "/".join(ant_vals) or ant_word,
                "description": f"无线模块射频天线/馈线端口（已归并至 {module_ref}）",
                "title": title_right,
                "subtitle": f"{ant_word}与匹配网络 · {conn_pg_info.get('pageCode', '')}",
                "pageName": conn_pg_info.get("page", ""),
                "pageCode": conn_pg_info.get("pageCode", ""),
                "shieldNets": sorted(shield_nets),
                "ncPinCount": len(nc_pins),
            },
            "middleChips": list(middle_chips.values()),
            "esdBlocks": list(esd_blocks.values()),
            "lanes": lanes,
            "upstreamLanes": upstream_lanes,
            "gpioSummary": gpio_summary,
            "ercIssues": erc_issues,
        }
        try:
            result["bspReview"] = self._build_bsp_review(result)
        except Exception:
            result["bspReview"] = None
        return result

    def _is_uart_transceiver_chip(self, ref: str | None, comps: dict[str, Any]) -> bool:
        """True only when ref is an actual UART/RS232/RS485 transceiver IC (not display PHY / SoC)."""
        if not ref or ref not in comps:
            return False
        c = comps[ref]
        v = f"{c.get('value', '')} {c.get('description', '')}".upper()
        if re.search(r"SP32\d|MAX32\d|MAX23\d|SP23\d|ICL32\d|SP48\d|MAX48\d|SN65HVD|SN75176|CH34[0-9]|CP210|FT23\d|PL230|RS-?232|RS-?485", v):
            return True
        pnames = [str(pi.get("name") or "").upper().strip() for pi in c.get("pins", {}).values()]
        has_drv = sum(1 for p in pnames if re.match(r"^(DIN\d*|T\dIN)$", p)) >= 2
        has_rec = sum(1 for p in pnames if re.match(r"^ROUT\d*B?$", p)) >= 2
        return bool(has_drv and has_rec)

    @staticmethod
    def _serial_partner_pin_name(pname: str) -> str | None:
        p = re.sub(r"[^A-Z0-9#]", "", str(pname or "").upper()).rstrip("#")
        for pat, repl in ((r"^DOUT(\d+)$", r"DIN\1"), (r"^DIN(\d+)$", r"DOUT\1"),
                          (r"^ROUT(\d+)B?$", r"RIN\1"), (r"^RIN(\d+)$", r"ROUT\1"),
                          (r"^T(\d)IN$", r"T\1OUT"), (r"^R(\d)OUT$", r"R\1IN"),
                          (r"^T(\d)OUT$", r"T\1IN"), (r"^R(\d)IN$", r"R\1OUT")):
            m = re.match(pat, p)
            if m:
                return re.sub(pat, repl, p)
        return None

    def _isolate_serial_channels(
        self, board: dict[str, Any], middle_chips: dict[str, dict[str, Any]],
        lanes: list[dict[str, Any]], upstream_lanes: list[dict[str, Any]], gpio_summary: list[dict[str, Any]],
    ) -> None:
        """For multi-port UART transceivers shared by JCOM2/JCOM3, keep only channels actually wired to this connector."""
        comps = board["components"]
        removed_ids: set[str] = set()
        removed_gpios: set[str] = set()

        for bref, mc in list(middle_chips.items()):
            if not self._is_uart_transceiver_chip(bref, comps):
                continue
            b_pins = comps[bref].get("pins", {})
            # Entry pins on this bridge reached by THIS interface's connector lanes
            entry_pns: set[str] = set()
            for ln in lanes:
                if ln.get("bridgeRef") != bref:
                    continue
                m = re.match(r"Pin\s+(\S+)\s*\(", ln.get("bridgeRightPin") or "")
                if m:
                    entry_pns.add(m.group(1))
            if not entry_pns:
                continue

            norm_to_pn = {
                re.sub(r"[^A-Z0-9]", "", str(pi.get("name") or "").upper()): pn
                for pn, pi in b_pins.items()
            }
            allowed_pns = set(entry_pns)
            for pn in list(entry_pns):
                pname = b_pins.get(pn, {}).get("name", "")
                partner = self._serial_partner_pin_name(pname)
                if partner:
                    pp = norm_to_pn.get(re.sub(r"[^A-Z0-9]", "", partner))
                    if pp:
                        allowed_pns.add(pp)

            ch_re = re.compile(r"^(DIN|DOUT|RIN|ROUT|T\d|R\d)", re.I)
            kept: list[dict[str, Any]] = []
            for ln in upstream_lanes:
                if ln.get("targetBridgeRef") != bref:
                    kept.append(ln)
                    continue
                m = re.match(r"Pin\s+(\S+)\s*\(", ln.get("bridgeLeftPin") or "")
                pn = m.group(1) if m else ""
                pname = b_pins.get(pn, {}).get("name", "") if pn else ""
                if pn and ch_re.match(str(pname).strip()) and pn not in allowed_pns:
                    removed_ids.add(ln.get("id") or "")
                    if ln.get("gpioPill") and ln["gpioPill"].get("gpio"):
                        removed_gpios.add(ln["gpioPill"]["gpio"])
                    continue
                kept.append(ln)
            upstream_lanes[:] = kept

            # Prune stale gpioSummary entries belonging only to removed cross-interface lanes
            remaining_lane_ids = {x.get("id") for x in upstream_lanes}
            surviving_gpios = {g.get("gpio") for g in gpio_summary if g.get("laneId") and g["laneId"] not in removed_ids}
            gpio_summary[:] = [
                g for g in gpio_summary
                if not (g.get("laneId") in removed_ids and (not g.get("gpio") or g["gpio"] not in surviving_gpios))
            ]

    def _lane_signal_brief(
        self, board: dict[str, Any], iface_meta: dict[str, Any], ln: dict[str, Any]
    ) -> str:
        """Derive short functional label from ACTUAL traced endpoints (bridge IC pin role + SoC mux + net)."""
        comps = board["components"]
        iface_cat = str(iface_meta.get("category") or "").lower()
        iface_txt = f"{iface_meta.get('id', '')} {iface_meta.get('name', '')}".upper()
        is_edp_if = "EDP" in iface_txt
        is_hdmi_if = "HDMI" in iface_txt and not is_edp_if
        is_dp_if = ("DP" in iface_txt or "MINIDP" in iface_txt) and not is_edp_if and not is_hdmi_if

        bref = ln.get("targetBridgeRef") or ln.get("bridgeRef")
        if not bref and ln.get("upstreamBridge"):
            bref = ln["upstreamBridge"].get("refdes")
        is_uart_br = self._is_uart_transceiver_chip(bref, comps)

        bp_label = ln.get("bridgeRightPin") if ln.get("bridgeRef") == bref and ln.get("bridgeRightPin") else ln.get("bridgeLeftPin")
        bp_u = ""
        bp_name = ""
        if bp_label:
            mm = re.search(r"\((.+)\)", str(bp_label))
            bp_name = (mm.group(1) if mm else str(bp_label)).strip()
            bp_u = bp_name.upper()

        sp = ln.get("socPin") or {}
        sp_pn = str(sp.get("pinName") or "")
        soc_mux = extract_mux_func(sp_pn, str(sp.get("net") or ""))

        sig = str(ln.get("connSignal") or "")
        nR = str(ln.get("netRight") or "")
        nL = str(ln.get("netLeft") or "")
        sp_net = str(sp.get("net") or "")
        sig_u = sig.upper()
        nR_u = nR.upper()
        blob = f"{sig} {nR} {nL} {sp_net} {bp_name} {soc_mux}".upper()

        def volt_brief() -> str | None:
            if re.search(r"VBUS", blob):
                return "VBUS供电"
            mv = re.search(r"(\d+(?:\.\d+)?)V(?![0-9])", sig_u)
            if mv:
                return f"{mv.group(1)}V供电"[:8]
            mv2 = re.search(r"(\d+)V(\d)(?![0-9])", sig_u)
            if mv2:
                return f"{mv2.group(1)}.{mv2.group(2)}V供电"
            mv3 = re.search(r"(\d+(?:\.\d+)?)V(?![0-9])", nR_u)
            if mv3:
                return f"{mv3.group(1)}V供电"[:8]
            return "电源供电"

        if ln.get("category") == "power":
            return volt_brief() or "电源供电"

        # Wireless-specific (kept consistent with previous labels)
        if ln.get("subType") == "rf_feed" or ln.get("category") == "rf":
            if "NFC" in iface_txt:
                return "NFC射频"
            if "GPS" in iface_txt:
                return "GPS射频"
            return "WiFi射频"
        if re.search(r"\b1PPS\b|\bPPS\b|PPS_GPS", blob):
            return "PPS授时"
        if "GPS_PWR_EN" in blob:
            return "电源使能"
        if "LNA_EN" in blob or "ANT_ON" in blob:
            return "天线LNA"
        if "WB_PTA" in blob:
            return "共存仲裁"
        if "BT_CLK" in blob:
            return "蓝牙时钟"
        if "BT_DATA" in blob:
            return "蓝牙数据"

        # Serial / UART transceiver paths — NEVER triggered by EDP/HDMI display TX lane names
        serial_ctx = (
            is_uart_br or ln.get("subType") == "custom_uart"
            or iface_cat == "uart" or iface_meta.get("serialKind")
            or bool(re.search(r"UART\d+_(?:TX|RX)(?:$|_)", soc_mux or ""))
        )
        if serial_ctx and not (ln.get("category") == "diff" and not is_uart_br and iface_cat != "uart"):
            if re.search(r"RS485|RS422|_485", blob):
                return "RS485差分"
            is_485_ctx = bool(iface_meta.get("serialKind") == "rs485" or (bref and re.search(r"SP48\d|MAX48\d|RS485", str(comps.get(bref, {}).get("value", "")).upper())))
            if is_485_ctx and re.search(r"RTSN|\bRTS\b", soc_mux + " " + nR_u) and bp_u not in ("TX", "RX", "DI", "DO"):
                return "方向控制"
            if is_uart_br or iface_cat == "uart":
                if re.search(r"CTSN", soc_mux) or re.search(r"(?:^|[_\W])CTS(?:$|[_\W])", sig_u + " " + nR_u):
                    return "允许发送"
                if re.search(r"RTSN", soc_mux) or re.search(r"(?:^|[_\W])RTS(?:$|[_\W])", sig_u + " " + nR_u):
                    return "请求发送"
            if re.search(r"(?:^|[_\W])DSR(?:$|[_\W])", blob):
                return "数据就绪"
            if re.search(r"(?:^|[_\W])DTR(?:$|[_\W])", blob):
                return "终端就绪"
            if re.search(r"(?:^|[_\W])DCD(?:$|[_\W])", blob):
                return "载波检测"
            # Direction from SoC UART mux (most reliable endpoint evidence)
            txm = re.search(r"UART\d+_TX", soc_mux)
            rxm = re.search(r"UART\d+_RX", soc_mux)
            if txm:
                return "串口发送"
            if rxm:
                return "串口接收"
            # Downstream connector-facing side or bridge pin: use connector net TXD/RXD or pin role
            for txt in (sig_u, nR_u):
                if re.search(r"TXD\d*|(?:^|[_\W])TX(?:$|[_\W])|_TX\d", txt) and "EDP" not in txt and "TMDS" not in txt:
                    return "串口发送"
                if re.search(r"RXD\d*|(?:^|[_\W])RX(?:$|[_\W])|_RX\d", txt) and "EDP" not in txt:
                    return "串口接收"
            bp_u = str(bp_name or "").upper()
            if re.match(r"^(DIN|T\dIN)", bp_u):
                return "串口发送"
            if re.match(r"^(ROUT|R\dOUT)", bp_u):
                return "串口接收"
            return "串口通信"

        # Display / eDP / DP / HDMI labels
        disp_ctx = iface_cat == "display" or is_edp_if or is_hdmi_if or is_dp_if or re.search(r"EDP_TX|HDMI_TX", sp_pn or "")
        if disp_ctx:
            bp_u = str(bp_name or "").upper()
            disp_src = f"{sig_u} {nR_u} {sp_net.upper()}"
            pwm_src = f"{sig_u} {nR_u} {bp_u}"
            # LVDS connector lane labels take precedence over dual-purpose bridge pin aliases (e.g. LDC0P/EDP_HPD)
            is_lvds_lane = bool(re.search(r"LVDS", sig_u)) or (re.match(r"^A(CLK|[0-3])", sig_u) and "LVDS" in iface_txt)
            if is_lvds_lane:
                if re.search(r"DET", sig_u):
                    return "屏插检测"
                if re.search(r"(ACLK|CLK)", sig_u):
                    return "LVDS时钟"
                lm = re.search(r"^A([0-3])[PM]", sig_u) or re.search(r"LDC([0-3])", bp_u)
                if lm:
                    return f"LVDS通道{lm.group(1)}"
            if "HPD" in sig_u or "HPD" in nR_u or "HPD" in bp_u:
                return "热插拔检测"
            if re.search(r"(?:^|[_\W])DET(?:$|[_\W])|LVDS_DET|DET_LVDS", f"{sig_u} {nR_u}") or "HPDET" in bp_u:
                return "屏插检测"
            if "AUX" in disp_src or "SBDP" in disp_src or "SBDN" in disp_src or ("AUX" in bp_u and not re.match(r"^(LDC|LL1C)", bp_u)):
                return "AUX辅助"
            if "HPD" in soc_mux and ("HPD" in sig_u or "HPD" in nR_u or ln.get("category") != "diff"):
                return "热插拔检测"
            if re.search(r"(BL_EN|BLK_EN|BL_ENABLE|BACKLIGHT_EN|BKLT_ON|ENABKL|BKLT_EN)", blob):
                return "背光使能"
            if re.search(r"PWM|DIM", pwm_src) and not re.search(r"DET", sig_u):
                return "背光调光" if re.search(r"(BL|BLK|BKLT|PWMOUT|PWM_IN|背光)", blob) else "PWM控制"
            ch_m = re.search(r"(?:EDP|HDMI)?_?TX_D?(\d+)", sp_pn.upper()) or re.search(r"(?:TX|LANE)(\d+)", sig_u) or re.search(r"(?:TX|LANE)(\d+)", nR_u)
            prefix = "eDP" if (is_edp_if or (not is_hdmi_if and ("EDP" in sp_pn.upper() or "EDP" in nR_u))) else ("HDMI" if is_hdmi_if else "DP")
            if ch_m:
                return f"{prefix}通道{ch_m.group(1)}"
            if ln.get("category") == "diff":
                return f"{prefix}差分" if prefix != "eDP" else "eDP数据"
            if re.search(r"(BL_PWR|12V.*BLK|BLK.*12V)", blob):
                return "背光供电"
            if ln.get("category") == "power" or "VDD_EN" in blob or "EDP_EN" in blob:
                return "显示供电" if "VDD_EN" not in blob else "屏电使能"

        # General control / bus labels
        if "BL_EN" in blob or "BLK_EN" in blob or "BACKLIGHT_EN" in blob:
            return "背光使能"
        if re.search(r"BL_PWM|BLK_PWM", blob) or ("PWM" in soc_mux and re.search(r"(BL|BLK|背光)", blob)):
            return "背光调光"
        if "HPD" in blob:
            return "热插拔检测"
        if "AUX" in blob:
            return "AUX辅助"
        if re.search(r"(?:^|[_\W])RST(?:$|[_\W])|RESET|RSTB|_RST\b", blob):
            return "硬件复位"
        if re.search(r"FORCEOFF|SHDN|PDN", blob):
            return "关断控制"
        if re.search(r"PMIC_.*VDC|AUTO_ON", blob):
            return "开机电源触发"
        if "SCL" in soc_mux or "SCL" in nR_u or "SCL" in sig_u:
            return "配置时钟"
        if "SDA" in soc_mux or "SDA" in nR_u or "SDA" in sig_u:
            return "配置数据"
        if re.search(r"I2C|MDIO|MDC", blob):
            return "管理总线"
        if re.search(r"(?:^|[_\W])INT\b|IRQ", blob):
            return "中断上报"
        if "SPI" in soc_mux or "SPI" in nR_u:
            return "SPI总线"
        if ln.get("regulator") and (ln.get("category") == "ctrl"):
            return "供电使能"
        if re.search(r"(?:^|[_\W])(EN|ENABLE)(?:$|[_\W])", blob):
            return "使能控制"
        if "WAKE" in blob:
            return "唤醒控制"
        if iface_cat == "usb" or "USB" in blob:
            if "VBUS" in blob:
                return "USB供电"
            if re.search(r"(?:USB.*D[PM]|\bDP\b|\bDM\b|USB_DP|USB_DM)", blob):
                return "USB数据"
        # 电源轨优先于通用控制/音频兜底（避免 VCC5V0_SYS_S5 被标为「功能控制」）
        if is_any_power_net(sig) and not re.search(r"(?:^|[_\W])(?:EN|RST|INT|CLK|DATA|TX|RX|DET|PWM|WAKE|ON)(?:$|[_\W])", sig_u):
            return volt_brief()
        if re.search(r"(?:^|[_\W])(?:I2S|SAI\d|AUDIO|LINEOUT|SPK|MIC)(?:$|[_\W])", blob):
            return "音频信号"
        if re.search(r"MIPI|CSI|CAM", blob) and ln.get("category") == "diff":
            return "摄像头数据"
        if ln.get("category") == "diff" or ln.get("polarity"):
            return "高速差分"
        if ln.get("category") == "gpio" or str((ln.get("gpioPill") or {}).get("gpio") or "").startswith("GPIO"):
            return "GPIO控制"
        if ln.get("category") == "ctrl":
            return "功能控制"
        return ""

    def _finalize_lane_metadata(
        self, board: dict[str, Any], iface_meta: dict[str, Any],
        lanes: list[dict[str, Any]], upstream_lanes: list[dict[str, Any]], gpio_summary: list[dict[str, Any]],
    ) -> None:
        comps = board["components"]
        # Isolate cross-interface channels on shared UART transceivers before building briefs
        bset = {ln.get("targetBridgeRef") for ln in upstream_lanes if ln.get("targetBridgeRef")}
        bset |= {ln.get("bridgeRef") for ln in lanes if ln.get("bridgeRef")}
        if bset:
            fake_mc = {b: {} for b in bset}
            self._isolate_serial_channels(board, fake_mc, lanes, upstream_lanes, gpio_summary)

        for ln in list(lanes) + list(upstream_lanes):
            bref = ln.get("bridgeRef") or ln.get("targetBridgeRef")
            is_uart_br = self._is_uart_transceiver_chip(bref, comps)
            # Serial lines on RS232 transceivers are logic/serial signals, not high-speed PHY diff pairs
            if is_uart_br and ln.get("category") == "diff" and not re.search(r"RS485|RS422", str(ln.get("connSignal") or "")):
                ln["category"] = "ctrl"
                ln["color"] = "purple"
                if ln.get("subType") == "diff_pair" and ln.get("subType") != "custom_uart":
                    ln["subType"] = "signal"

            sp = ln.get("socPin")
            if sp and sp.get("pinName"):
                gnum_tag = extract_gpio_number(sp["pinName"], sp.get("net", "")) or ""
                csig_up = str(ln.get("connSignal", "")).upper()
                pref = "EDP" if ("EDP" in csig_up and (ln.get("category") == "diff" or "AUX" in csig_up)) else ""
                if not pref and "DP_TX_" in str(sp["pinName"]) and ("DP" in csig_up or "DP" in str(ln.get("netRight") or "").upper() or re.search(r"\(D\d[PN]\)", str(ln.get("bridgeLeftPin") or ""))):
                    pref = "DP"
                sp["displayName"] = clean_soc_pin_display(sp["pinName"], sp.get("net", ""), pref)
                sp["muxFunc"] = extract_mux_func(sp["pinName"], sp.get("net", ""))
                if gnum_tag:
                    sp["gpioNum"] = gpio_linux_number(gnum_tag)

            gp = ln.get("gpioPill")
            if gp and sp and sp.get("pinName"):
                clean_g = extract_gpio_number(sp["pinName"], sp.get("net", "")) or gp.get("gpio")
                if clean_g and len(str(clean_g)) <= 20:
                    gp["gpio"] = clean_g
                    gp["gpioNum"] = gpio_linux_number(clean_g) if str(clean_g).startswith("GPIO") else None
                    gp["label"] = f"{clean_g} ({sp['ball']}) · {gp.get('net', '')}"

            # LVDS physical lane pairs are differential signals (not generic control lines)
            if ln.get("bridgeRef") and ln.get("category") == "ctrl":
                csig = str(ln.get("connSignal") or "").upper()
                bp_txt = str(ln.get("bridgeRightPin") or "").upper()
                if ("LVDS" in str(iface_meta.get("id", "")).upper() and re.match(r"^A(CLK|[0-3])[PM]_", csig)) or re.search(r"\((LDC\d[PN]|ACLK|LL\d[CNP]+)", bp_txt):
                    if not re.search(r"(DET|PWM|BKLT|BL_EN|HPD|BK)", csig):
                        ln["category"] = "diff"
                        ln["color"] = "blue"

            ln["signalBrief"] = self._lane_signal_brief(board, iface_meta, ln)

        # Normalize and enrich bottom-left GPIO summary cards
        cleaned_gs: list[dict[str, Any]] = []
        seen_g_keys: set[tuple[str, str, str]] = set()
        for g in gpio_summary:
            gcopy = dict(g)
            raw_g = str(gcopy.get("gpio") or "")
            gnum_tag = extract_gpio_number(raw_g, str(gcopy.get("net") or ""))
            if gnum_tag:
                gcopy["gpio"] = gnum_tag
            elif len(raw_g) > 20 or "|" in raw_g:
                f = extract_mux_func(raw_g, str(gcopy.get("net") or ""))
                gcopy["gpio"] = f[:18] if f else (raw_g[:18] or "CTRL")
            g["gpio"] = gcopy["gpio"]
            if str(gcopy["gpio"]).startswith("GPIO"):
                gcopy["gpioNum"] = gpio_linux_number(gcopy["gpio"])
                g["gpioNum"] = gcopy["gpioNum"]
            # Keep laneId resolvable after isolation pruning; skip orphan laneIds that no longer exist
            lid = gcopy.get("laneId")
            valid_ids = {x.get("id") for x in lanes} | {x.get("id") for x in upstream_lanes}
            if lid and lid not in valid_ids:
                continue
            k = (str(gcopy.get("gpio")), str(gcopy.get("ball")), str(gcopy.get("net")))
            if k in seen_g_keys:
                continue
            seen_g_keys.add(k)
            cleaned_gs.append(gcopy)
        gpio_summary[:] = cleaned_gs

    def _describe_single_connector(self, ref: str, comp: dict[str, Any], pagemap: dict[str, Any], board: dict[str, Any] | None = None) -> dict[str, Any]:
        val = comp.get("value", "")
        desc = comp.get("description", "")
        pg = self._page_of(ref, pagemap)
        npins = len(comp.get("pins", {}))
        u = f"{ref} {val} {desc} {pg}".upper()

        if "EDP" in ref.upper() or ("EDP" in pg.upper() and npins >= 20):
            return {"id": ref, "refs": [ref], "category": "display", "icon": "display", "name": "eDP 显示接口", "badgeSub": f"{ref} · 30-Pin FPC ({val})", "priority": 100}
        if "MINIDP" in u or "MDP" in val.upper():
            return {"id": ref, "refs": [ref], "category": "display", "icon": "minidp", "name": "MiniDP 显示接口", "badgeSub": f"{ref} · 20-Pin mDP", "priority": 96}
        if "HDMI" in ref.upper() or "HDMI" in val.upper() or ("HDMI" in pg.upper() and npins >= 15):
            return {"id": ref, "refs": [ref], "category": "display", "icon": "display", "name": f"HDMI 显示接口 ({ref})", "badgeSub": f"{ref} · {npins}-Pin", "priority": 95}
        if npins <= 4:
            pin_nets_h = " ".join(str(pi.get("net") or "") for pi in comp.get("pins", {}).values()).upper()
            if re.search(r"(CSCL|CSDA|I2C.*SCL|SCL.*I2C|_SCL\b|_SDA\b)", pin_nets_h):
                return {"id": ref, "refs": [ref], "category": "other", "icon": "conn", "name": f"I2C/DDC 调试接口 ({ref})", "badgeSub": f"{ref} · {npins}-Pin ({val})", "priority": 30}
        if "USB-C" in u or "TYPE_C" in u or "TYPE-C" in u:
            return {"id": ref, "refs": [ref], "category": "usb", "icon": "usbc", "name": "USB Type-C / DP 接口", "badgeSub": f"{ref} · Full-Featured Type-C", "priority": 93}
        if "USB" in ref.upper() or "USB PORT" in pg.upper():
            return {"id": ref, "refs": [ref], "category": "usb", "icon": "usb", "name": f"USB 2.0 接口 ({ref})", "badgeSub": f"{ref} · 双层 Type-A ({val})", "priority": 89}
        if board and ("COM" in ref.upper() or "UART" in u):
            nets_d = board.get("nets", {})
            comps_d = board.get("components", {})
            roles_d = board.get("roles", {})
            pin_nets = [
                str(pi.get("net") or "") for pi in comp.get("pins", {}).values()
                if pi.get("net") and pi.get("net") != "NC" and not is_ground_net(str(pi.get("net")))
            ]
            net_blob = " ".join(pin_nets).upper()
            trans_kinds: set[str] = set()
            for r_n in pin_nets:
                for nb_r in nets_d.get(r_n, {}):
                    if roles_d.get(nb_r) == "bridge_ic":
                        if re.search(r"SP485|MAX48|RS485|SN65HVD", f"{comps_d[nb_r].get('value', '')} {comps_d[nb_r].get('description', '')}", re.IGNORECASE):
                            trans_kinds.add("rs485")
                        elif self._is_uart_transceiver_chip(nb_r, comps_d):
                            trans_kinds.add("rs232")
            has_485 = "RS485" in net_blob or "RS422" in net_blob or ("rs485" in trans_kinds and "rs232" not in trans_kinds)
            has_232 = "RS232" in net_blob or "rs232" in trans_kinds
            if has_485 or has_232:
                kind_txt = "RS485" if has_485 and not has_232 else "RS232"
                return {
                    "id": ref, "refs": [ref], "category": "uart", "icon": "uart",
                    "name": f"{kind_txt} 串口接口 ({ref})",
                    "badgeSub": f"{ref} · {val} · {kind_txt}",
                    "priority": 88 if kind_txt == "RS232" else 87,
                    "serialKind": "rs485" if kind_txt == "RS485" else "rs232",
                }
        if "LVDS" in ref.upper() and "EDP" not in u and "MINIDP" not in u:
            return {"id": ref, "refs": [ref], "category": "display", "icon": "display", "name": f"LVDS 显示接口 ({ref})", "badgeSub": f"{ref} · {npins}-Pin ({val})", "priority": 89}
        if ref.upper().startswith("COM") or ("RJ45" in val.upper() and "COM" in pg.upper()):
            return {"id": ref, "refs": [ref], "category": "uart", "icon": "uart", "name": f"RS232 串口 ({ref})", "badgeSub": f"{ref} · RJ45 串口座", "priority": 86}
        if ref.upper() == "MSR":
            return {"id": ref, "refs": [ref], "category": "uart", "icon": "uart", "name": "MSR 磁条卡/扩展串口", "badgeSub": f"{ref} · 10-Pin (USB+RS232)", "priority": 83}
        if "DEBUG" in ref.upper() or "UART" in u:
            return {"id": ref, "refs": [ref], "category": "uart", "icon": "uart", "name": f"Debug 调试串口 ({ref})", "badgeSub": f"{ref} · {npins}-Pin Header", "priority": 81}
        if "LAN" in ref.upper() or "ETHERNET" in u or ("RJ45" in val.upper() and "LAN" in pg.upper()):
            return {"id": ref, "refs": [ref], "category": "lan", "icon": "lan", "name": f"千兆以太网口 ({ref})", "badgeSub": f"{ref} · RJ45 1000M", "priority": 85}
        if "CAM" in ref.upper() or "CAMERA" in pg.upper():
            return {"id": ref, "refs": [ref], "category": "camera", "icon": "camera", "name": "MIPI CSI 摄像头接口", "badgeSub": f"{ref} · {val} ({npins}-Pin)", "priority": 78}
        if "CASH" in ref.upper():
            return {"id": ref, "refs": [ref], "category": "power", "icon": "cash", "name": "24V 钱箱控制接口", "badgeSub": f"{ref} · RJ11 6P6C", "priority": 72}
        if "DCIN" in ref.upper() or "DCJACK" in u:
            return {"id": ref, "refs": [ref], "category": "power", "icon": "power", "name": "DC 12V 电源输入口", "badgeSub": f"{ref} · {val}", "priority": 68}
        if "ANT" in ref.upper() or "NFC_ANT" in ref.upper():
            return {"id": ref, "refs": [ref], "category": "rf", "icon": "rf", "name": f"RF 天线接口 ({ref})", "badgeSub": f"{ref} · {val}", "priority": 30}
        profiled = self._describe_by_signal_profile(ref, comp, pagemap, board)
        if profiled:
            return profiled
        # 无法从信号推断时，仍以真实引脚网络给出可读描述，而非空泛占位
        sigs = [
            str(pi.get("net") or "").strip().upper()
            for pi in comp.get("pins", {}).values()
            if pi.get("net") and str(pi.get("net")).upper() != "NC" and not is_ground_net(str(pi.get("net")))
        ]
        brief = "/".join(dict.fromkeys(sigs))[:48] or f"{npins}-Pin"
        return {"id": ref, "refs": [ref], "category": "other", "icon": "conn", "name": "通用扩展接口", "badgeSub": f"{ref} · {brief} · {val or f'{npins}-Pin'}", "priority": 48}

    def _describe_by_signal_profile(
        self, ref: str, comp: dict[str, Any], pagemap: dict[str, Any], board: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """按连接器真实引脚网络与一跳相邻器件推断具体接口功能，避免泛化命名。"""
        pins = comp.get("pins", {})
        nets: list[str] = []
        for pi in pins.values():
            n = str(pi.get("net") or "").strip()
            if n and n.upper() != "NC" and not is_ground_net(n):
                nets.append(n)
        if not nets:
            return None
        sig = " ".join(nets).upper()
        ref_u = ref.upper()
        val = str(comp.get("value") or "")
        val_u = val.upper()
        pkg = val or f"{len(pins)}-Pin"
        page_u = self._page_of(ref, pagemap).upper()

        adj_txt = ""
        if board:
            board_nets = board.get("nets", {})
            comps = board.get("components", {})
            adj_refs = {
                f"{r} {comps[r].get('value', '')}"
                for n in set(nets)
                for r in board_nets.get(n, {})
                if r != ref and r in comps
            }
            adj_txt = " ".join(sorted(adj_refs)).upper()

        def out(name: str, category: str, icon: str, brief: str, priority: int = 55, **extra: Any) -> dict[str, Any]:
            return {
                "id": ref, "refs": [ref], "category": category, "icon": icon,
                "name": name, "badgeSub": f"{ref} · {brief} · {pkg}",
                "priority": priority, **extra,
            }

        # 1) M.2 / NGFF Key-B/M 扩展槽（PCIe/SATA/USB + UIM）
        if "NGFF" in val_u or "M.2" in val_u or ("UIM_PWR" in sig and ("PERN0" in sig or "SATA" in sig)):
            return out("M.2 NGFF (SSD/4G) 扩展槽", "other", "conn", "PCIe/SATA/USB + UIM SIM", 62)
        # 2) Mini PCIe 扩展槽（PCIe x1 + USB + SIM 预留；部分板卡 PCIe 差分按自动网络名命名）
        if "MINIPCIE" in val_u or ("PERN0" in sig and "PETP0" in sig and ("CLKREQ" in sig or "REFCLK" in sig)) or re.search(r"(?:^|[_\W])PE_(?:RX|TX)[NP]", sig):
            return out("Mini PCIe 扩展槽", "other", "conn", "PCIe x1 + USB + SIM", 61)
        # 3) TF / microSD 卡座（兼容 TF_CMD/TF_D0 与 CMD/DATA0 两种命名）
        if (re.search(r"(?:^|[_\W])(?:TF_)?CMD(?:$|[_\W])", sig)
                and re.search(r"(?:^|[_\W])(?:TF_)?CLK(?:$|[_\W])", sig)
                and re.search(r"(?:^|[_\W])(?:TF_)?(?:D0|DATA0)(?:$|[_\W])", sig)):
            return out("TF (microSD) 存储卡座", "other", "conn", "SDIO 4-bit + 插卡检测", 60)
        # 4) SIM 卡接口（含外置 SIM 排座与卡座）
        if "SIM_VPP" in sig or "SIM_PWR" in sig or ("VCC" in sig and "RESET" in sig and "VPP" in sig and "IO" in sig):
            return out("SIM 卡接口", "other", "conn", "SIM 电源/时钟/数据/检测", 59)
        # 5) 触摸屏 I2C 接口
        if "TP_SDA" in sig or "TP_SCL" in sig or ("TOUCH" in sig and "SDA" in sig):
            return out("电容触摸屏接口", "touch", "touch", "I2C 触摸 + 中断/复位", 74)
        # 6) 耳机 / 麦克风音频口（词边界避免 PMIC 中的 MIC 误命中）
        if re.search(r"(?:^|[_\W])(?:HP_MIC|HPOUT|EAR_L|EAR_R|HP_L|HP_R|MIC_IN|MIC_BIAS)(?:$|[_\W])", sig) or "AUDIO_1X1" in val_u:
            return out("耳机/麦克风音频接口", "audio", "audio", "左右声道 + Mic + 插入检测", 66)
        # 7) 喇叭功放输出
        if re.search(r"OUT-LP|OUT-RP|SPK_|SPEAKER", sig) or re.search(r"NS4251|MAX98357|TAS25\d\d", adj_txt):
            return out("喇叭音频输出接口", "audio", "audio", "左右声道差分功放输出", 65)
        # 8) 可编程 GPIO 扩展排针
        gpio_hits = re.findall(r"\bJ?GPIO_?(\d+)\b", sig)
        if len(set(gpio_hits)) >= 3 or ("JGPIO_" in sig and "GPIO" in ref_u):
            rails = [s for s in dict.fromkeys(nets) if re.search(r"\d+P\d|\d+V|\+?V\d", s.upper())]
            gpio_tag = f"GPIO{gpio_hits[0]}~{gpio_hits[-1]}" if len(gpio_hits) >= 2 else "GPIO"
            brief = f"{gpio_tag} + {'/'.join(rails[:3])}" if rails else f"{gpio_tag} 扩展"
            return out("可编程 GPIO 扩展排针", "gpio", "panel", brief[:52], 56)
        # 9) 自动开机 / PMIC 电源控制排针
        if re.search(r"PMIC_.*(?:VDC|ON|EN)|AUTO_ON|PWRBTN|\bPWRBT\b", sig) or "AUTO_ON" in ref_u:
            return out("自动开机/PMIC 电源控制排针", "power", "power", "系统待机供电 + PMIC 开机触发", 67)
        # 10) 电源输出扩展座（如 24V 钱箱/打印供电）
        vout = re.search(r"\+?V(\d+(?:P\d+)?)S?_(PRINTF|OUT|EXT)|DC_OUT", sig + " " + ref_u)
        if vout:
            volt = f"{vout.group(1).replace('P', '.')}V" if vout.lastindex and vout.group(1) else "DC"
            net_name = next((s for s in nets if "PRINTF" in s.upper() or "OUT" in s.upper()), nets[0])
            return out(f"{volt} 外设电源输出座", "power", "power", net_name, 64)
        # 11) 电源输入扩展座
        if "DCIN" in sig or "DC_IN" in ref_u:
            return out("DC 电源输入扩展座", "power", "power", "DCIN 主电源输入", 63)
        # 12) 显示面板/背光供电排针（LVDS/屏相关页、以电源网络为主且无数据/控制线）
        if (("LVDS" in page_u or "PANEL" in page_u)
                and sum(1 for n in nets if is_any_power_net(n)) >= 2
                and not re.search(r"(?:^|[_\W])(?:SDA|SCL|TX|RX|DATA|CLK|INT|RST)(?:$|[_\W])", sig)):
            return out("显示面板供电排针", "power", "power", "/".join(dict.fromkeys(nets))[:36], 62)
        return None

    def get_interface_trace(self, schematic_path: str, interface_id: str) -> dict[str, Any]:
        board = self.load_schematic(schematic_path)
        for iface in board["interfaces"]:
            if iface["id"].upper() == interface_id.upper():
                return iface["_cachedTrace"]
        # 兼容归并前的旧天线接口 ID（如 ANT1 / GPS_ANT / NFC_ANT1）：自动映射到所属无线功能模块
        for iface in board["interfaces"]:
            if any(str(a).upper() == str(interface_id).upper() for a in iface.get("antRefs", [])):
                return iface["_cachedTrace"]
        if board["interfaces"]:
            return board["interfaces"][0]["_cachedTrace"]
        raise ValueError(f"No external interfaces discovered in {schematic_path}")

    # -------------------------------------------------------------------------
    # Core Multi-Hop Cross-Page Circuit Topology Tracer
    # -------------------------------------------------------------------------
    def _trace_interface_internal(self, board: dict[str, Any], iface_meta: dict[str, Any]) -> dict[str, Any]:
        comps = board["components"]
        nets = board["nets"]
        roles = board["roles"]
        pagemap = board["pagemap"]
        soc_ref = board["socRef"]
        pmic_refs = set(board["pmicRefs"])
        conn_refs = iface_meta["refs"]

        if iface_meta.get("moduleRef"):
            return self._trace_wireless_module_internal(board, iface_meta)

        # Track everything belonging to this interface's functional subgraph
        visited_pages: set[str] = set()
        for r in conn_refs:
            pc = self._page_code_of(r, pagemap)
            if pc != "P??":
                visited_pages.add(pc)

        lanes: list[dict[str, Any]] = []
        middle_chips: dict[str, dict[str, Any]] = {}
        esd_blocks: dict[str, dict[str, Any]] = {}
        gpio_summary: list[dict[str, Any]] = []
        seen_gpios: set[str] = set()
        erc_issues: list[dict[str, Any]] = []
        seen_erc_keys: set[str] = set()

        def add_erc(code: str, severity: str, title: str, detail: str, target_ref: str = "", target_net: str = "", lane_id: str = "") -> None:
            k = f"{code}|{target_ref}|{target_net}|{title}"
            if k not in seen_erc_keys:
                seen_erc_keys.add(k)
                erc_issues.append({
                    "id": f"erc_{len(erc_issues)+1}",
                    "code": code,
                    "severity": severity,
                    "title": title,
                    "detail": detail,
                    "targetRef": target_ref,
                    "targetNet": target_net,
                    "laneId": lane_id,
                })

        # Add synthetic symbol pinless errors if applicable
        for r in conn_refs:
            if r in board["syntheticWarnings"]:
                w = board["syntheticWarnings"][r]
                add_erc(w["code"], w["severity"], w["title"], w["detail"], target_ref=r)

        # Step 1: Group connector pins by net (so multi-pin power rails like Pin 12-13 +V3.3S_EDP or Pin 26-29 EDP1_V12_BLK become 1 crisp lane!)
        net_to_conn_pins: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        shield_nets: set[str] = set()
        nc_pins: list[str] = []

        for cref in conn_refs:
            c_pins = comps.get(cref, {}).get("pins", {})
            for pn, pinfo in sorted(c_pins.items(), key=lambda x: pin_sort_key(x[0])):
                net = pinfo.get("net", "NC")
                pname = pinfo.get("name", "") or pn
                if net == "NC":
                    nc_pins.append(f"{cref}.{pn}" if len(conn_refs) > 1 else pn)
                    continue
                if is_ground_net(net):
                    shield_nets.add(net)
                    continue
                net_to_conn_pins[net].append((cref, pn, pname))

        # Check dense sensor electrode buses (e.g., Touch JTX/JRX having >16 channels going straight to TU1)
        electrode_groups: dict[str, list[tuple[str, list[tuple[str, str, str]]]]] = defaultdict(list)
        normal_conn_nets: list[tuple[str, list[tuple[str, str, str]]]] = []
        for net, pin_tuples in net_to_conn_pins.items():
            if re.match(r"^(TX|RX)\d{1,2}$", net.upper()):
                grp = net.upper()[:2]
                electrode_groups[grp].append((net, pin_tuples))
            else:
                normal_conn_nets.append((net, pin_tuples))

        # Collapse TX00..TX42 / RX00..RX28 if >10 channels
        for grp, items in sorted(electrode_groups.items()):
            if len(items) > 10:
                first_net, last_net = items[0][0], items[-1][0]
                # Find target touch controller IC
                target_ic = None
                for net, _ in items[:5]:
                    for r in nets.get(net, {}):
                        if roles.get(r) == "bridge_ic":
                            target_ic = r
                            break
                if target_ic:
                    self._register_middle_chip(middle_chips, target_ic, comps, roles, pagemap, visited_pages)
                cref0 = items[0][1][0][0]
                p_first = items[0][1][0][1]
                p_last = items[-1][1][-1][1]
                lanes.append({
                    "id": f"lane_bus_{grp}",
                    "category": "diff",
                    "subType": "bus",
                    "color": "blue",
                    "connRef": cref0,
                    "connPinLabel": f"{cref0} Pin {p_first}..{p_last}",
                    "connSignal": f"{first_net}..{last_net} ({len(items)} 通道电极总线)",
                    "netRight": f"{grp}[0..{len(items)-1}]",
                    "bridgeRef": target_ic,
                    "bridgeRightPin": f"{grp}0..{grp}{len(items)-1}",
                    "socPin": None,
                    "socSignal": None,
                    "inlinePassives": [],
                    "regulator": None,
                    "shifter": None,
                    "gpioPill": None,
                    "errors": [],
                })
            else:
                normal_conn_nets.extend(items)

        # Trace each functional connector net!
        for net, pin_tuples in normal_conn_nets:
            crefs = sorted({t[0] for t in pin_tuples})
            pnums = [t[1] for t in pin_tuples]
            pnames = [t[2] for t in pin_tuples if t[2] != t[1]]
            pin_label = self._format_pin_range(crefs[0] if len(conn_refs) > 1 else "", pnums)
            sig_label = pnames[0] if pnames and not re.match(r"^N\d{5,}$", pnames[0]) else net
            if re.match(r"^N\d{5,}$", sig_label):
                sig_label = self._resolve_human_net_name(net, conn_refs, comps, nets, roles) or sig_label

            lane_id = f"lane_{len(lanes)+1}"
            # Inspect shunt ESD diodes/arrays sitting directly on this connector net
            self._collect_esd_on_net(net, lane_id, comps, nets, roles, esd_blocks, add_erc)

            # Determine if this net is a power supply rail or a signal/control net
            net_deg = sum(len(ps) for ps in nets.get(net, {}).values())
            if is_any_power_net(net, net_deg) or self._is_regulator_output_net(net, comps, nets, roles):
                power_lane = self._trace_power_net(
                    lane_id, net, pin_label, sig_label, board, visited_pages, middle_chips, gpio_summary, seen_gpios, add_erc
                )
                lanes.append(power_lane)
            else:
                sig_lane = self._trace_signal_from_connector(
                    lane_id, net, pin_label, sig_label, conn_refs, board, visited_pages, middle_chips, esd_blocks, gpio_summary, seen_gpios, add_erc
                )
                lanes.append(sig_lane)

        # Step 2: Expand ALL intermediate bridge/hub/PHY/PD/Touch ICs upstream toward SoC (and multi-hop bridges like COM1: SP3243 -> CP2102N -> FE8.1 USB Hub -> MT8391 SoC!)
        bridge_queue = [r for r in list(middle_chips.keys()) if roles.get(r) in {"bridge_ic", "transformer"}]
        expanded_bridges: set[str] = set()
        upstream_lanes: list[dict[str, Any]] = []

        # 记录每个桥片被当前接口链路进入的引脚集合（用于多通道芯片通道/端口筛选）
        entry_pins_by_chip: dict[str, set[str]] = defaultdict(set)
        for ln in lanes:
            br = ln.get("bridgeRef")
            mm = re.match(r"Pin\s+(\S+)\s*\(", ln.get("bridgeRightPin") or "")
            if br and mm:
                entry_pins_by_chip[br].add(mm.group(1))

        while bridge_queue:
            bref = bridge_queue.pop(0)
            if bref in expanded_bridges:
                continue
            expanded_bridges.add(bref)
            if bref not in middle_chips:
                self._register_middle_chip(middle_chips, bref, comps, roles, pagemap, visited_pages)

            new_up_lanes, newly_found_bridges = self._trace_bridge_upstream(
                bref, expanded_bridges, conn_refs, board, visited_pages, middle_chips, esd_blocks,
                gpio_summary, seen_gpios, add_erc, entry_pins_by_chip,
            )
            upstream_lanes.extend(new_up_lanes)
            for nb in newly_found_bridges:
                if nb not in expanded_bridges and nb not in bridge_queue and len(expanded_bridges) < 6:
                    bridge_queue.append(nb)

        # Step 2.5: 按当前接口整理转换芯片（相关通道、供电、BSP 控制脚、剪枝与排序）
        self._enrich_middle_chips(
            middle_chips, lanes, upstream_lanes, board, conn_refs, visited_pages, gpio_summary, seen_gpios, add_erc
        )

        # Step 3: Check official universal-netlist ERC findings relevant to all components/nets in this interface chain!
        involved_refs = set(conn_refs) | set(middle_chips.keys()) | set(esd_blocks.keys())
        for ln in lanes + upstream_lanes:
            for pas in ln.get("inlinePassives", []):
                involved_refs.add(pas["refdes"])
            if ln.get("regulator"):
                involved_refs.add(ln["regulator"]["refdes"])
            if ln.get("shifter"):
                for sr in ln["shifter"].get("refs", []):
                    involved_refs.add(sr)

        self._check_erc_and_domain_rules(
            iface_meta, involved_refs, lanes, upstream_lanes, esd_blocks, board, add_erc
        )

        if soc_ref:
            soc_pc = self._page_code_of(soc_ref, pagemap)
            if soc_pc != "P??":
                visited_pages.add(soc_pc)

        sorted_pages = sorted(visited_pages, key=lambda x: (int(x[1:]) if x[1:].isdigit() else 99, x))

        # Step 2.8: 按真实连接落点生成标签简述、规范 GPIO 编号并隔离共享串口收发芯片通道
        self._finalize_lane_metadata(board, iface_meta, lanes, upstream_lanes, gpio_summary)

        # Build clean SoC & Connector summary blocks
        soc_comp = comps.get(soc_ref, {}) if soc_ref else {}
        soc_pages = sorted({p["pageCode"] for p in pagemap.get("part_pages", {}).get(soc_ref or "", [])})
        conn_primary = conn_refs[0]
        conn_pg_info = (pagemap.get("part_pages", {}).get(conn_primary) or [{}])[0]

        result = {
            "interfaceId": iface_meta["id"],
            "title": iface_meta["name"],
            "subtitle": iface_meta["badgeSub"],
            "category": iface_meta["category"],
            "pagesCrossed": sorted_pages,
            "soc": {
                "refdes": soc_ref or "SOC",
                "partName": soc_comp.get("value") or "Main SoC",
                "title": f"{soc_ref} · {soc_comp.get('value', 'SoC')} (SoC)" if soc_ref else "SoC 主处理器",
                "subtitle": f"主处理器 · {', '.join(soc_pages[:3]) or 'Page 05'}",
            },
            "connector": {
                "refdes": "/".join(conn_refs),
                "partName": comps.get(conn_primary, {}).get("value", ""),
                "description": comps.get(conn_primary, {}).get("description", ""),
                "title": f"{'/'.join(conn_refs)} · {comps.get(conn_primary, {}).get('value') or iface_meta['name']}",
                "subtitle": f"对外接口座子 · {conn_pg_info.get('pageCode', '')} ({conn_pg_info.get('page', '')})",
                "pageName": conn_pg_info.get("page", ""),
                "pageCode": conn_pg_info.get("pageCode", ""),
                "shieldNets": sorted(shield_nets),
                "ncPinCount": len(nc_pins),
            },
            "middleChips": list(middle_chips.values()),
            "esdBlocks": list(esd_blocks.values()),
            "lanes": lanes,
            "upstreamLanes": upstream_lanes,
            "gpioSummary": gpio_summary,
            "ercIssues": erc_issues,
        }
        try:
            result["bspReview"] = self._build_bsp_review(result)
        except Exception:
            result["bspReview"] = None
        return result

    @staticmethod
    def _resolve_human_net_name(
        net: str,
        conn_refs: list[str],
        comps: dict[str, dict[str, Any]],
        nets: dict[str, dict[str, list[str]]],
        roles: dict[str, str],
    ) -> str | None:
        """Peek 1 hop across a series damping resistor/fuse/cap when connector pin sits on an auto-named N123456 stub."""
        for ref in nets.get(net, {}):
            if ref in conn_refs:
                continue
            if roles.get(ref) in {"res", "fuse", "bead", "cap", "short"} and len(comps.get(ref, {}).get("pins", {})) == 2:
                for pi in comps[ref]["pins"].values():
                    onet = pi.get("net", "")
                    if onet and onet != net and not is_ground_net(onet) and onet != "NC" and not re.match(r"^N\d{5,}$", onet):
                        return onet.replace("_C", "")
        return None

    @staticmethod
    def _format_pin_range(prefix_ref: str, pins: list[str]) -> str:
        pfx = f"{prefix_ref}." if prefix_ref else "Pin "
        nums = [int(p) for p in pins if p.isdigit()]
        if len(nums) == len(pins) and len(nums) >= 2:
            nums.sort()
            if nums[-1] - nums[0] == len(nums) - 1:
                return f"{pfx}{nums[0]}-{nums[-1]}"
        if len(pins) <= 3:
            return f"{pfx}{','.join(pins)}"
        return f"{pfx}{pins[0]}..{pins[-1]}({len(pins)}p)"

    def _register_middle_chip(
        self,
        middle_chips: dict[str, dict[str, Any]],
        ref: str,
        comps: dict[str, dict[str, Any]],
        roles: dict[str, str],
        pagemap: dict[str, Any],
        visited_pages: set[str],
    ) -> None:
        if ref in middle_chips:
            return
        comp = comps.get(ref, {})
        pc = self._page_code_of(ref, pagemap)
        if pc != "P??":
            visited_pages.add(pc)
        val = comp.get("value", "")
        desc = comp.get("description", "")
        role = roles.get(ref, "bridge_ic")

        # Detect attached crystal if any
        xtal_label = None
        for pinfo in comp.get("pins", {}).values():
            pnet = pinfo.get("net", "")
            if "XTAL" in pnet.upper() or "XIN" in pnet.upper() or "XO" in str(pinfo.get("name", "")).upper():
                middle_xtal = pnet
                break
        else:
            middle_xtal = None

        role_badge = "转换/控制芯片"
        u = f"{val} {desc}".upper()
        if "MIPI" in u and "EDP" in u:
            role_badge = "MIPI → eDP 转换芯片"
        elif "HUB" in u or "FE8.1" in u:
            role_badge = "USB 2.0 集线器 (Hub)"
        elif "CP2102" in u or "CH343" in u:
            role_badge = "USB → UART 桥接芯片"
        elif "SP3243" in u or "RS-232" in u:
            role_badge = "RS-232 电平收发器"
        elif "AN8801" in u or "ETHERNET PHY" in u or "RTL8211" in u:
            role_badge = "千兆以太网 PHY"
        elif role == "transformer" or "TRAN_1000M" in u:
            role_badge = "网络隔离变压器"
        elif "RT1715" in u:
            role_badge = "Type-C PD 协议芯片"
        elif "AM84B" in u or "TOUCH" in u:
            role_badge = "电容触控主控芯片"
        elif "RS0104" in u or "RS0204" in u:
            role_badge = "4位双向电平转换芯片"
        elif "ASW3742" in u or ("MUX" in u and "SWITCH" in u) or ("2:1" in u and "SWITCH" in u):
            role_badge = "高速信号开关 / 2:1 Mux"
        elif "EJ899" in u or ("6:4" in u and "MUX" in u):
            role_badge = "USB-C PD / 6:4 Mux"
        elif "MT6637" in u or "WIFI" in u or "WLAN" in u:
            role_badge = "Wi-Fi/BT 无线模块"
        elif "DPX" in u or "SAW" in u or "SAFQA" in u:
            role_badge = "SAW 滤波器 / 双工器"
        elif "MXDLN" in u:
            role_badge = "GNSS 低噪声放大器 (LNA)"
        elif "LC79H" in u:
            role_badge = "GNSS 定位模块"
        elif "PN7220" in u or "NFC" in u:
            role_badge = "NFC 控制器"
        elif "AMP" in u or "EMA2011" in u or "AD51652" in u:
            role_badge = "Class-D 音频功放"

        middle_chips[ref] = {
            "refdes": ref,
            "partName": val,
            "role": role,
            "roleBadge": role_badge,
            "description": desc,
            "pageCode": pc,
            "pageName": self._page_of(ref, pagemap),
            "pinCount": len(comp.get("pins", {})),
            "crystal": None,
        }

    def _collect_esd_on_net(
        self,
        net: str,
        lane_id: str,
        comps: dict[str, dict[str, Any]],
        nets: dict[str, dict[str, list[str]]],
        roles: dict[str, str],
        esd_blocks: dict[str, dict[str, Any]],
        add_erc: Any,
    ) -> None:
        if not net or net == "NC" or is_ground_net(net):
            return
        for ref, pins in nets.get(net, {}).items():
            r_role = roles.get(ref)
            if r_role in {"esd_array", "esd_diode"}:
                comp = comps.get(ref, {})
                c_pins = comp.get("pins", {})
                gnd_ok = any(is_ground_net(pi.get("net", "")) for pi in c_pins.values())
                nc_gnd_pins = [
                    pn for pn, pi in c_pins.items()
                    if pi.get("net") == "NC" and ("GND" in str(pi.get("name", "")).upper() or (r_role == "esd_array" and pn in {"3", "8"}))
                ]
                blk = esd_blocks.setdefault(ref, {
                    "refdes": ref,
                    "partName": comp.get("value", "TVS/ESD"),
                    "kind": r_role,
                    "grounded": gnd_ok and not nc_gnd_pins,
                    "ncGndPins": nc_gnd_pins,
                    "protectedNets": [],
                    "laneIds": [],
                })
                if net not in blk["protectedNets"]:
                    blk["protectedNets"].append(net)
                if lane_id not in blk["laneIds"]:
                    blk["laneIds"].append(lane_id)
                if not gnd_ok or nc_gnd_pins:
                    add_erc(
                        "pin.ungrounded_gnd",
                        "error",
                        f"未接地: ESD 保护器件 {ref} GND 引脚悬空 (NC)",
                        f"{ref} ({comp.get('value')}) 接地引脚未连接到 GND 网络，ESD 泄放回路失效。",
                        target_ref=ref,
                        target_net=net,
                        lane_id=lane_id,
                    )

    def _is_regulator_output_net(
        self,
        net: str,
        comps: dict[str, dict[str, Any]],
        nets: dict[str, dict[str, list[str]]],
        roles: dict[str, str],
    ) -> bool:
        for ref, pins in nets.get(net, {}).items():
            if roles.get(ref) == "regulator":
                for pn in pins:
                    pname = str(comps[ref]["pins"].get(pn, {}).get("name", "")).upper()
                    if any(k in pname for k in ["OUT", "VOUT", "VCC", "SW", "LX"]) or pn == "1":
                        return True
            if roles.get(ref) == "fuse":
                return True
        return False

    def _trace_power_net(
        self,
        lane_id: str,
        net: str,
        pin_label: str,
        sig_label: str,
        board: dict[str, Any],
        visited_pages: set[str],
        middle_chips: dict[str, dict[str, Any]],
        gpio_summary: list[dict[str, Any]],
        seen_gpios: set[str],
        add_erc: Any,
    ) -> dict[str, Any]:
        comps = board["components"]
        nets = board["nets"]
        roles = board["roles"]
        pagemap = board["pagemap"]
        soc_ref = board["socRef"]

        is_backlight = any(k in net.upper() or k in sig_label.upper() for k in ["BLK", "VLED", "LED+", "BL_", "BACKLIGHT"])
        inline_passives: list[dict[str, Any]] = []
        reg_info: dict[str, Any] | None = None
        soc_pin_info: dict[str, str] | None = None
        gpio_pill: dict[str, str] | None = None
        shifter_info: dict[str, Any] | None = None

        # Step A: Check if net passes through a series Fuse / Bead / Inductor / Diode / Copper short / Power PMOS first
        cur_net = net
        visited_nets = {cur_net}
        for _ in range(3):
            cur_deg = sum(len(ps) for ps in nets.get(cur_net, {}).values())
            if is_global_power_rail(cur_net, cur_deg):
                break
            progressed = False
            for ref, pins in nets.get(cur_net, {}).items():
                r_role = roles.get(ref)
                if r_role in {"fuse", "bead", "ind", "short", "diode"} and len(comps[ref].get("pins", {})) == 2:
                    # Do not traverse shunt TVS diodes to GND
                    other_nets = [pi.get("net", "") for pn, pi in comps[ref]["pins"].items() if pi.get("net") != cur_net]
                    if not other_nets:
                        continue
                    onet = other_nets[0]
                    if not onet or onet == "NC" or is_ground_net(onet) or onet in visited_nets:
                        continue
                    # For diodes, verify it connects to a power/SW rail (like Schottky D11 SS34 from U3 SW to +V24S, or D61 on VBUS)
                    inline_passives.append({
                        "refdes": ref,
                        "kind": r_role,
                        "value": comps[ref].get("value", ""),
                    })
                    visited_pages.add(self._page_code_of(ref, pagemap))
                    cur_net = onet
                    visited_nets.add(cur_net)
                    progressed = True
                    break
                elif r_role == "mosfet" and len(comps[ref].get("pins", {})) >= 5:
                    # High-current power MOSFET switch (like Q53 AON7403 on TC_VBUS <-> TC1_VBUS, or Q2 FKBA3115 on +V12S)
                    c_pins = comps[ref]["pins"]
                    other_pwr = [
                        pi.get("net", "") for pi in c_pins.values()
                        if pi.get("net") not in {cur_net, "NC"} and not is_ground_net(pi.get("net", "")) and is_any_power_net(pi.get("net", ""))
                    ]
                    if other_pwr and other_pwr[0] not in visited_nets:
                        inline_passives.append({
                            "refdes": ref,
                            "kind": "power_mos",
                            "value": comps[ref].get("value", ""),
                        })
                        cur_net = other_pwr[0]
                        visited_nets.add(cur_net)
                        progressed = True
                        break
            if not progressed:
                break

        # Step B: Find Regulator / Load Switch / LDO / Boost / Buck driving cur_net or net
        for check_n in list(visited_nets):
            for ref, pins in nets.get(check_n, {}).items():
                if roles.get(ref) == "regulator":
                    c_pins = comps[ref].get("pins", {})
                    # Check if check_n is output/SW of this regulator (not merely VIN shared by 20 regulators on +V5AL/+V3.3S!)
                    hit_pnames = [str(c_pins.get(pn, {}).get("name", "")).upper() for pn in pins]
                    is_vin_only = all("IN" in nm for nm in hit_pnames if nm) and sum(len(v) for v in nets.get(check_n, {}).values()) > 14
                    if is_vin_only:
                        continue
                    reg_info = self._extract_regulator_details(ref, check_n, board, visited_pages, add_erc, lane_id)
                    break
            if reg_info:
                break

        # Step C: If regulator has an EN control net, trace EN back to SoC GPIO (including through MOSFET level shifters!)
        if reg_info and reg_info.get("enNet"):
            en_trace = self._trace_control_to_soc(reg_info["enNet"], {reg_info["refdes"]}, board, visited_pages)
            if en_trace:
                soc_pin_info = en_trace["socPin"]
                shifter_info = en_trace.get("shifter")
                gpio_tag = en_trace["gpioTag"]
                func_desc = f"{sig_label} 供电使能 ({reg_info['refdes']})"
                gpio_pill = {
                    "gpio": gpio_tag,
                    "ball": soc_pin_info["ball"],
                    "net": soc_pin_info["net"],
                    "label": f"{gpio_tag} ({soc_pin_info['ball']}) · {soc_pin_info['net']}",
                    "sublabel": func_desc,
                }
                if gpio_tag not in seen_gpios:
                    seen_gpios.add(gpio_tag)
                    gpio_summary.append({
                        "gpio": gpio_tag,
                        "ball": soc_pin_info["ball"],
                        "net": soc_pin_info["net"],
                        "targetNet": net,
                        "role": "背光/高压使能" if is_backlight else "供电负载开关/LDO使能",
                        "detail": f"控制 {reg_info['refdes']} ({reg_info['partName']}) 输出 {net}",
                        "laneId": lane_id,
                        "color": "amber" if is_backlight else "green",
                    })

        return {
            "id": lane_id,
            "category": "power",
            "subType": "backlight_power" if is_backlight else "power_rail",
            "color": "amber" if is_backlight else "red",
            "connPinLabel": pin_label,
            "connSignal": sig_label,
            "netRight": net,
            "sourceRail": reg_info["vinNet"] if reg_info else cur_net,
            "inlinePassives": inline_passives,
            "regulator": reg_info,
            "shifter": shifter_info,
            "socPin": soc_pin_info,
            "gpioPill": gpio_pill,
        }

    def _extract_regulator_details(
        self,
        ref: str,
        out_net: str,
        board: dict[str, Any],
        visited_pages: set[str],
        add_erc: Any,
        lane_id: str,
    ) -> dict[str, Any]:
        comps = board["components"]
        nets = board["nets"]
        roles = board["roles"]
        pagemap = board["pagemap"]
        comp = comps[ref]
        val = comp.get("value", "")
        desc = comp.get("description", "")
        visited_pages.add(self._page_code_of(ref, pagemap))

        vin_net = ""
        en_net = ""
        gnd_ok = False
        kind = "负载开关 / LDO"
        u = f"{val} {desc}".upper()
        if "TPS55340" in u or "MP3302" in u or "ÉÝÑ¹" in u or "升压" in desc:
            kind = "DC-DC 升压转换器 (Boost)"
        elif "SM8103" in u or "SM8082" in u or "STEP-DOWN" in u or "BUCK" in u:
            kind = "DC-DC 降压转换器 (Buck)"
        elif "LDO" in u or "GS7150" in u or "RS1562" in u or "UP8801" in u:
            kind = "低压差线性稳压 (LDO)"
        elif "SGM2526" in u or "EFUSE" in u:
            kind = "可编程限流开关 (eFuse)"
        elif "GS7632" in u or "SWITCH" in u:
            kind = "电源负载开关"

        for pn, pinfo in comp.get("pins", {}).items():
            pname = str(pinfo.get("name", "")).upper()
            pnet = pinfo.get("net", "")
            if is_ground_net(pnet):
                gnd_ok = True
                continue
            # Detect symbol pin semantic mismatch! (e.g. U11 GS7150WST Pin 3 named 'GND' in reused gate symbol OE/A/GND/Y/VCC but wired to GPIO16 EDP1_BRPWR_EN_H!)
            if pname in {"GND", "VSS"} and pnet not in {"NC", ""} and not is_ground_net(pnet):
                en_net = en_net or pnet
                add_erc(
                    "symbol.pin_semantic_mismatch",
                    "warning",
                    f"符号引脚名错位: {ref} Pin{pn} 符号标为 '{pname}' 实接控制信号",
                    f"{ref} ({val}) 复用了非标准原理图符号，Pin{pn} 符号名为 {pname}，实际连接网络 {pnet} (LDO 使能端 EN)，请核对 SOT23-5 封装引脚顺序。",
                    target_ref=ref,
                    target_net=pnet,
                    lane_id=lane_id,
                )
                continue

            if any(k in pname for k in ["EN", "SHDN", "ON"]) and pnet not in {"NC", ""}:
                en_net = pnet
            elif (any(k in pname for k in ["IN", "VIN"]) or (pname == "OE" and "GS7150" in val.upper())) and pnet not in {"NC", out_net}:
                vin_net = pnet
                # Trace across 0-ohm series input resistor (e.g. R364 0-ohm from +V3.3S to U20.VIN, or R27 0-ohm from +V12S to U3.VIN)
                for r2 in nets.get(pnet, {}):
                    if roles.get(r2) in {"res", "bead", "ind", "fuse"} and len(comps[r2].get("pins", {})) == 2:
                        for pi2 in comps[r2]["pins"].values():
                            n2 = pi2.get("net", "")
                            if n2 != pnet and is_any_power_net(n2, sum(len(v) for v in nets.get(n2, {}).values())):
                                vin_net = n2

        return {
            "refdes": ref,
            "partName": val,
            "kind": kind,
            "vinNet": vin_net or "+V_SYS",
            "outNet": out_net,
            "enNet": en_net,
            "grounded": gnd_ok,
            "pageCode": self._page_code_of(ref, pagemap),
        }

    def _trace_control_to_soc(
        self,
        start_net: str,
        exclude_refs: set[str],
        board: dict[str, Any],
        visited_pages: set[str],
    ) -> dict[str, Any] | None:
        """BFS across series resistors & 1-stage / 2-stage MOSFET level shifters back to SoC (or PMIC) GPIO/PWM pin."""
        comps = board["components"]
        nets = board["nets"]
        roles = board["roles"]
        pagemap = board["pagemap"]
        soc_ref = board["socRef"]
        pmic_refs = set(board["pmicRefs"])

        # A power rail itself is never a GPIO control signal (prevents e.g. VDD5/+5V_SYS leaking into control traces)
        if not start_net or start_net == "NC" or is_ground_net(start_net):
            return None
        s_deg = sum(len(ps) for ps in nets.get(start_net, {}).values())
        if is_global_power_rail(start_net, s_deg) or re.match(r"^(?:\+?V\d|V\d|VCC|VDD|VBUS|VBAT|PWR)", str(start_net).upper()):
            return None

        queue: list[tuple[str, list[dict[str, Any]], list[str]]] = [(start_net, [], [])]
        visited = {start_net}

        while queue:
            cur_net, passives, mosfets = queue.pop(0)
            if not cur_net or cur_net == "NC" or is_ground_net(cur_net):
                continue
            net_deg = sum(len(ps) for ps in nets.get(cur_net, {}).values())
            if is_global_power_rail(cur_net, net_deg) and cur_net != start_net:
                continue

            # Check if SoC (or PMIC) is directly on cur_net!
            for host_ref in ([soc_ref] if soc_ref else []) + list(pmic_refs):
                if host_ref and host_ref in nets.get(cur_net, {}):
                    ball = nets[cur_net][host_ref][0]
                    pinfo = comps[host_ref]["pins"].get(ball, {})
                    pname = pinfo.get("name", ball)
                    gpio_tag = extract_gpio_tag(pname, cur_net) or str(ball)
                    shifter = None
                    if mosfets:
                        stages = len(mosfets)
                        m_vals = comps[mosfets[0]].get("value", "NMOS")
                        shifter = {
                            "refs": mosfets,
                            "label": f"{'+'.join(mosfets)} · {m_vals}",
                            "mode": "1.8V → 3.3V 双级同相电平转换" if stages >= 2 else "MOSFET 电平转换/驱动",
                        }
                    return {
                        "socPin": {
                            "hostRef": host_ref,
                            "ball": ball,
                            "pinName": pname,
                            "net": cur_net,
                        },
                        "gpioTag": gpio_tag,
                        "passives": passives,
                        "shifter": shifter,
                    }

            if len(passives) + len(mosfets) >= 5:
                continue

            # Traverse series resistors (< 2.2K, or 0-100 ohm damping resistors) and MOSFET Drain->Gate level shifters!
            for ref, pins in nets.get(cur_net, {}).items():
                if ref in exclude_refs:
                    continue
                r_role = roles.get(ref)
                c_pins = comps.get(ref, {}).get("pins", {})

                if r_role in {"res", "bead", "short"} and len(c_pins) == 2:
                    val_str = comps[ref].get("value", "")
                    # Skip pull-ups/pull-downs AND high-value bias/divider resistors (>2.2K):
                    # they are DC bias networks, not series signal paths (prevents shorting adjacent control nets together).
                    if self._is_pullup_resistor_to_rail(ref, cur_net, comps, nets):
                        continue
                    if r_role == "res":
                        ohms = parse_res_ohm(val_str)
                        if ohms is not None and ohms > 2200:
                            continue
                    for op, oinfo in c_pins.items():
                        onet = oinfo.get("net", "")
                        if onet and onet not in visited and not is_ground_net(onet) and onet != "NC":
                            visited.add(onet)
                            visited_pages.add(self._page_code_of(ref, pagemap))
                            queue.append((onet, passives + [{"refdes": ref, "kind": r_role, "value": val_str}], mosfets))

                elif r_role == "bridge_ic" and len(c_pins) <= 8 and not is_global_power_rail(cur_net, net_deg):
                    # Single-gate logic buffer / isolator hop (e.g. SN74AHCT1G125: input A -> output Y)
                    # Only traverse when entering on an input pin (A / IN / DIN), never on OE/VCC/EN.
                    val_b = str(comps[ref].get("value") or "").upper()
                    pname_here = [str(c_pins.get(p, {}).get("name", "")).upper() for p in pins if p in c_pins]
                    is_in_pin = any(re.match(r"^(A|IN|DIN|DI1?)$", x) for x in pname_here)
                    if is_in_pin and (re.search(r"(74.*1G|74LVC|SN74|AHCT|HC1G|EL357|TCMT|LTV|ISOLAT|CA-IS)", val_b) or (len(c_pins) <= 6 and any(str(pi.get("name", "")).upper() == "Y" for pi in c_pins.values()) and re.search(r"1G\d|74", val_b))):
                        for op, oi in c_pins.items():
                            oname = str(oi.get("name") or "").upper().strip()
                            onet = oi.get("net") or ""
                            if oname in ("Y", "Y#", "OUT", "DOUT", "OUT1") and onet and onet not in visited and onet != "NC" and not is_ground_net(onet):
                                deg_b = sum(len(v) for v in nets.get(onet, {}).values())
                                if deg_b <= 25 and not is_global_power_rail(onet, deg_b):
                                    visited.add(onet)
                                    visited_pages.add(self._page_code_of(ref, pagemap))
                                    queue.append((onet, passives + [{"refdes": ref, "kind": "buffer", "value": comps[ref].get("value", "")}], mosfets))

                elif r_role == "mosfet" and len(c_pins) in {3, 5, 6}:
                    # Support BOTH:
                    # 1) Inverting/Driver NMOS stage (Source=GND, signal traces Drain -> Gate)
                    # 2) Bidirectional Pass-Gate NMOS level shifter (Gate=1.8V/3.3V supply rail, signal passes Drain <-> Source!)
                    next_nets = self._mosfet_next_nets(c_pins, pins)
                    if True:
                        for n_cand in next_nets:
                            if not n_cand or n_cand in visited or is_ground_net(n_cand) or n_cand == "NC":
                                continue
                            cand_deg = sum(len(ps) for ps in nets.get(n_cand, {}).values())
                            if is_global_power_rail(n_cand, cand_deg) or is_any_power_net(n_cand, cand_deg):
                                continue
                            visited.add(n_cand)
                            visited_pages.add(self._page_code_of(ref, pagemap))
                            queue.append((n_cand, passives, mosfets + ([] if ref in mosfets else [ref])))
                elif r_role == "bridge_ic" and self._is_level_translator(comps[ref]):
                    # Dedicated level translator IC
                    for op, oinfo in c_pins.items():
                        onet = oinfo.get("net", "")
                        if onet and onet not in visited and not is_ground_net(onet) and not is_any_power_net(onet):
                            visited.add(onet)
                            queue.append((onet, passives, mosfets + [ref]))
        return None

    @staticmethod
    def _is_pullup_resistor_to_rail(
        ref: str, cur_net: str, comps: dict[str, dict[str, Any]], nets: dict[str, dict[str, list[str]]]
    ) -> bool:
        c_pins = comps[ref].get("pins", {})
        for pi in c_pins.values():
            onet = pi.get("net", "")
            if onet != cur_net:
                if is_ground_net(onet):
                    return True
                deg = sum(len(v) for v in nets.get(onet, {}).values())
                if is_global_power_rail(onet, deg) or is_any_power_net(onet, deg):
                    return True
        return False

    def _trace_signal_from_connector(
        self,
        lane_id: str,
        net: str,
        pin_label: str,
        sig_label: str,
        conn_refs: list[str],
        board: dict[str, Any],
        visited_pages: set[str],
        middle_chips: dict[str, dict[str, Any]],
        esd_blocks: dict[str, dict[str, Any]],
        gpio_summary: list[dict[str, Any]],
        seen_gpios: set[str],
        add_erc: Any,
    ) -> dict[str, Any]:
        """Trace one signal pin/net from external connector across series passives/chokes/shifters to Bridge IC or SoC."""
        comps = board["components"]
        nets = board["nets"]
        roles = board["roles"]
        pagemap = board["pagemap"]
        soc_ref = board["socRef"]
        pmic_refs = set(board["pmicRefs"])

        # First try MOSFET/GPIO control path (e.g. BL_ENABLE, BL_PWM_DIM, CONFIG2, HPD, CASH BOX_CTLOUT, DEBUG_UART)
        u_sig = f"{net} {sig_label}".upper()
        is_bl_sig = any(k in u_sig for k in ["BL_EN", "BLK_EN", "BL_ENABLE", "BLK_EN", "BLKEN", "BLEN", "BL_PWM", "BLK_PWM", "PWM_DIM", "BKLT_ON", "BACKLIGHT_EN", "BL_PWR"])
        is_hpd_sig = "HPD" in u_sig or "CONFIG" in u_sig or "SENSE" in u_sig or "SENSOR" in u_sig

        # Traverse series AC-coupling caps, series resistors, beads, common-mode chokes and discrete MOSFET
        # level-shift / driver circuits toward SoC or Bridge IC (GPIO control circuits are part of the chain!)
        queue: list[tuple[str, list[dict[str, Any]], list[str]]] = [(net, [], [])]
        visited = {net}
        hit_soc = None
        hit_bridge = None
        final_passives: list[dict[str, Any]] = []
        chain_mosfets: list[str] = []
        end_net = net

        while queue:
            cur_net, passives, mosfets = queue.pop(0)
            self._collect_esd_on_net(cur_net, lane_id, comps, nets, roles, esd_blocks, add_erc)

            # Direct hit on SoC or PMIC?
            for host_ref in ([soc_ref] if soc_ref else []) + list(pmic_refs):
                if host_ref and host_ref in nets.get(cur_net, {}):
                    ball = nets[cur_net][host_ref][0]
                    pname = comps[host_ref]["pins"].get(ball, {}).get("name", ball)
                    hit_soc = {"hostRef": host_ref, "ball": ball, "pinName": pname, "net": cur_net}
                    final_passives = passives
                    chain_mosfets = mosfets
                    end_net = cur_net
                    break
            if hit_soc:
                break

            # Hit on an active Bridge / PHY / Hub / PD / Touch / Audio IC?
            for ref, pins in nets.get(cur_net, {}).items():
                if ref in conn_refs:
                    continue
                if roles.get(ref) in {"bridge_ic", "transformer"}:
                    pn = pins[0]
                    pname = comps[ref]["pins"].get(pn, {}).get("name", pn)
                    self._register_middle_chip(middle_chips, ref, comps, roles, pagemap, visited_pages)
                    hit_bridge = {"refdes": ref, "pin": pn, "pinName": pname, "net": cur_net}
                    final_passives = passives
                    chain_mosfets = mosfets
                    end_net = cur_net
                    break
            if hit_bridge:
                break

            if len(passives) + len(mosfets) >= 4:
                continue

            # Step across series 2-pin passives (AC cap, 0-1K series resistor, bead, inductor, copper short) or 4-pin CM choke!
            for ref, pins in nets.get(cur_net, {}).items():
                if ref in conn_refs:
                    continue
                r_role = roles.get(ref)
                c_pins = comps[ref].get("pins", {})

                if r_role in {"cap", "res", "bead", "ind", "short"} and len(c_pins) == 2:
                    if r_role in {"res", "cap"} and self._is_pullup_resistor_to_rail(ref, cur_net, comps, nets):
                        continue
                    for op, oinfo in c_pins.items():
                        onet = oinfo.get("net", "")
                        if onet and onet not in visited and not is_ground_net(onet) and onet != "NC":
                            # Check differential P/N polarity swap across series component!
                            p_in, p_out = signal_polarity(cur_net), signal_polarity(onet)
                            pol_swap = bool(p_in and p_out and p_in != p_out)
                            if pol_swap:
                                add_erc(
                                    "diff.polarity_swap",
                                    "error",
                                    f"信号反接: {ref} 两侧差分极性交叉 ({cur_net} ↔ {onet})",
                                    f"串联器件 {ref} ({comps[ref].get('value')}) 一侧为 {p_in} 极性 ({cur_net})，另一侧接至 {p_out} 极性 ({onet})。",
                                    target_ref=ref,
                                    target_net=cur_net,
                                    lane_id=lane_id,
                                )
                            visited.add(onet)
                            visited_pages.add(self._page_code_of(ref, pagemap))
                            queue.append((onet, passives + [{
                                "refdes": ref,
                                "kind": r_role,
                                "value": comps[ref].get("value", ""),
                                "polaritySwap": pol_swap,
                            }], mosfets))

                elif r_role == "cm_choke" and len(c_pins) == 4:
                    # Common-mode choke: determine coupled pass-through pin (usually 1<->2 and 4<->3, or 1<->4 and 2<->3)
                    in_pin = pins[0]
                    out_pin = self._choke_partner_pin(c_pins, in_pin)
                    if out_pin and out_pin in c_pins:
                        onet = c_pins[out_pin].get("net", "")
                        if onet and onet not in visited and not is_ground_net(onet) and onet != "NC":
                            p_in, p_out = signal_polarity(cur_net), signal_polarity(onet)
                            pol_swap = bool(p_in and p_out and p_in != p_out)
                            if pol_swap:
                                add_erc(
                                    "diff.polarity_swap",
                                    "error",
                                    f"信号反接: 共模电感 {ref} 差分极性交叉 ({cur_net} ↔ {onet})",
                                    f"共模电感 {ref} Pin{in_pin} ({cur_net}) 穿过后变为相反极性 Pin{out_pin} ({onet})。",
                                    target_ref=ref,
                                    target_net=cur_net,
                                    lane_id=lane_id,
                                )
                            visited.add(onet)
                            visited_pages.add(self._page_code_of(ref, pagemap))
                            queue.append((onet, passives + [{
                                "refdes": ref,
                                "kind": "cm_choke",
                                "value": comps[ref].get("value", ""),
                                "polaritySwap": pol_swap,
                            }], mosfets))

                elif r_role == "mosfet" and len(c_pins) in {3, 5, 6}:
                    # Discrete MOSFET GPIO circuit: pass-gate level shifter (HPD / CONFIG strap) or inverting driver
                    for n_cand in self._mosfet_next_nets(c_pins, pins):
                        if n_cand in visited or is_ground_net(n_cand) or n_cand == "NC":
                            continue
                        cand_deg = sum(len(ps) for ps in nets.get(n_cand, {}).values())
                        if is_global_power_rail(n_cand, cand_deg) or is_any_power_net(n_cand, cand_deg):
                            continue
                        visited.add(n_cand)
                        visited_pages.add(self._page_code_of(ref, pagemap))
                        queue.append((n_cand, passives, mosfets + ([] if ref in mosfets else [ref])))

        # If neither SoC nor Bridge was hit via pure passives, check MOSFET level-shifter / driver chain (like BL_ENABLE -> Q36 -> Q37 -> GPIO15, BL_PWM_DIM -> Q40 -> Q41 -> DISP_PWM0, CONFIG2 -> Q20 -> GPIO04, BOX_CTLOUT1 -> Q9 -> ... -> GPIO)!
        shifter_info = None
        gpio_pill = None
        if chain_mosfets and (hit_soc or hit_bridge):
            m_vals = comps[chain_mosfets[0]].get("value", "NMOS")
            shifter_info = {
                "refs": chain_mosfets,
                "label": f"{'+'.join(chain_mosfets)} · {m_vals}",
                "mode": "MOSFET GPIO 控制/电平转换电路",
            }
        if not hit_soc and not hit_bridge:
            ctrl_trace = self._trace_control_to_soc(net, set(conn_refs), board, visited_pages)
            if ctrl_trace:
                hit_soc = ctrl_trace["socPin"]
                shifter_info = ctrl_trace.get("shifter")
                final_passives = ctrl_trace.get("passives", [])
                end_net = hit_soc["net"]

        # Classify lane category & color + build GPIO/PWM pill if terminated at SoC GPIO/PWM/UART/I2C!
        pol = signal_polarity(net) or signal_polarity(end_net)
        is_uart_br = bool(hit_bridge and self._is_uart_transceiver_chip(hit_bridge["refdes"], comps))
        if is_uart_br and not re.search(r"(RS485|RS422|485RTX|_RT[+-])", u_sig):
            category = "ctrl"
        else:
            category = "diff" if pol or any(k in u_sig for k in ["AUX", "MIPI_CSI", "MIPI_DSI", "CSI", "DSI", "MDI", "RGMII"]) or re.search(r"(?:^|[_\W])(?:TX\d[PN]?|RX\d[PN]?|TXD\d?|RXD\d?|D\d[PN])(?:$|[_\W])", u_sig) else "ctrl"
        color = "blue" if category == "diff" else "purple"

        # Custom protocol multiplexing on a standard interface pin
        # (e.g. MiniDP LANE3_P/N carrying RS232_TX3/RX3 via U26 SP3243EEY-L)
        bridge_hint = ""
        if hit_bridge:
            b_ref = hit_bridge["refdes"]
            bridge_hint = f"{b_ref} {hit_bridge['pinName']} {comps.get(b_ref, {}).get('value', '')}"
        u_full = f"{u_sig} {bridge_hint}".upper()
        sig_up = str(sig_label or "").upper()
        std_pin = bool(re.search(r"LANE\d|DP\d|AUX|TMDS|MIPI|USB|HS[+-]?\d", sig_up))
        is_custom_uart = bool(
            hit_bridge and std_pin
            and self._is_uart_transceiver_chip(hit_bridge["refdes"], comps)
            and re.search(r"(RS232|RS485|UART\d|SP324|MAX32|CH34[23]|CP210)", u_full)
        )
        custom_function = None
        if is_custom_uart:
            category = "ctrl"
            color = "purple"
            custom_function = "定制串口 (RS232/UART)"
            add_erc(
                "connector.custom_uart_mux",
                "info",
                f"接口定制串口复用：{pin_label} ({sig_label}) → {hit_bridge['refdes']}.{hit_bridge['pin']} ({hit_bridge['pinName']})",
                f"标准接口引脚 {sig_label} 实际网络 {net} 经 {hit_bridge['refdes']} 接入 RS232/UART，BSP 需按串口通道配置并避免与显示 PHY 冲突",
                target_ref=hit_bridge["refdes"],
                target_net=net,
                lane_id=lane_id,
            )

        if is_bl_sig:
            category = "gpio"
            color = "amber" if "PWM" in u_sig else "green"
        elif is_hpd_sig:
            category = "ctrl"
            color = "purple"

        if hit_soc:
            gpio_tag = extract_gpio_tag(hit_soc["pinName"], hit_soc["net"])
            mux_func = extract_mux_func(hit_soc["pinName"], hit_soc["net"])
            sig_net_u = f"{sig_label} {net}".upper()
            is_pwm_dim = bool(re.search(r"(BL_PWM|BLK_PWM|PWM.*DIM|BL.*PWM|PWM_DIM|DISP_PWM|_PWM\b)", sig_net_u)) and not bool(re.search(r"(BL_EN|BLK_EN|BL_ENABLE|BLK_EN\b)", sig_net_u))
            if gpio_tag and (not pol or "UART" in mux_func or "SCL" in mux_func or "SDA" in mux_func):
                if not is_custom_uart and not is_hpd_sig and (is_bl_sig or "PWM" in mux_func or "GPIO" in mux_func or "EN" in u_sig or "SCL" in mux_func or "SDA" in mux_func or "UART" in mux_func):
                    if not pol or is_bl_sig:
                        category = "gpio" if not re.search(r"(SCL|SDA|I2C)", u_sig) else "ctrl"
                        color = "amber" if (is_pwm_dim or "PWM" in mux_func and "BL_EN" not in u_sig and "BL_ENABLE" not in u_sig) else "green"
                        if re.search(r"(BL_EN|BLK_EN|BL_ENABLE|HPD)", u_sig):
                            color = "green"
                role_txt = (
                    "背光调光 (PWM)" if is_pwm_dim else
                    ("背光使能 (BL_EN)" if is_bl_sig else
                     ("热插拔/状态检测" if is_hpd_sig else
                      ("I2C 配置时钟" if "SCL" in u_sig or "SCL" in mux_func else
                       ("I2C 配置数据" if "SDA" in u_sig or "SDA" in mux_func else
                        ("串口通信" if "UART" in mux_func or "UART" in u_sig else
                         ("接口硬件复位" if "RST" in u_sig else "GPIO / 接口控制"))))))
                )
                gpio_pill = {
                    "gpio": gpio_tag,
                    "ball": hit_soc["ball"],
                    "net": hit_soc["net"],
                    "label": f"{gpio_tag} ({hit_soc['ball']}) · {hit_soc['net']}",
                    "sublabel": role_txt,
                }
                if gpio_tag not in seen_gpios and not is_custom_uart and (gpio_tag.startswith("GPIO") or "PWM" in mux_func or "RST" in u_sig or "HPD" in u_sig or "UART" in mux_func or "SCL" in mux_func or "SDA" in mux_func or "EN" in u_sig):
                    seen_gpios.add(gpio_tag)
                    gpio_summary.append({
                        "gpio": gpio_tag,
                        "ball": hit_soc["ball"],
                        "net": hit_soc["net"],
                        "targetNet": net,
                        "role": role_txt,
                        "detail": f"{hit_soc['hostRef']}.{hit_soc['ball']} → {shifter_info['label'] + ' → ' if shifter_info else ''}{pin_label} ({sig_label})",
                        "laneId": lane_id,
                        "color": color,
                    })

        return {
            "id": lane_id,
            "category": category,
            "subType": "custom_uart" if is_custom_uart else ("diff_pair" if pol else "signal"),
            "customFunction": custom_function,
            "polarity": pol,
            "color": color,
            "connPinLabel": pin_label,
            "connSignal": sig_label,
            "netRight": net,
            "netLeft": end_net,
            "bridgeRef": hit_bridge["refdes"] if hit_bridge else None,
            "bridgeRightPin": f"Pin {hit_bridge['pin']} ({hit_bridge['pinName']})" if hit_bridge else None,
            "socPin": hit_soc,
            "inlinePassives": final_passives,
            "regulator": None,
            "shifter": shifter_info,
            "gpioPill": gpio_pill,
        }

    @staticmethod
    def _choke_partner_pin(c_pins: dict[str, dict[str, Any]], in_pin: str) -> str | None:
        # In most 4-pin CMC footprints (like CHK1..CHK67 in Cadence): 1<->2 and 4<->3, OR 1<->4 and 2<->3.
        # Disambiguate automatically by checking which candidate pin shares the same polarity or base signal family!
        in_net = c_pins.get(in_pin, {}).get("net", "")
        in_pol = signal_polarity(in_net)
        candidates_a = {"1": "2", "2": "1", "3": "4", "4": "3"}
        candidates_b = {"1": "4", "4": "1", "2": "3", "3": "2"}
        pa = candidates_a.get(in_pin)
        pb = candidates_b.get(in_pin)
        if pa and pb and pa in c_pins and pb in c_pins:
            pol_a = signal_polarity(c_pins[pa].get("net", ""))
            pol_b = signal_polarity(c_pins[pb].get("net", ""))
            if in_pol and pol_a == in_pol and pol_b != in_pol:
                return pa
            if in_pol and pol_b == in_pol and pol_a != in_pol:
                return pb
        return pa

    @staticmethod
    def _mosfet_next_nets(c_pins: dict[str, dict[str, Any]], pins: list[str]) -> list[str]:
        """Signal nets reachable through a discrete MOSFET (inverting driver / pass-gate level shifter / dual NMOS).

        For a 3/5-pin single MOSFET any other pin of the channel can carry the signal (G<->D inverter,
        D<->S pass-gate). For a 6-pin dual NMOS the two channels are kept separate:
        dual 2N7002DW convention chA=(G1=5, S1=4, D1=3), chB=(G2=2, S2=1, D2=6).
        """
        out: list[str] = []
        for pn in pins:
            if len(c_pins) == 6:
                if pn in {"5", "4", "3"}:
                    others = ["5", "4", "3"]
                elif pn in {"2", "1", "6"}:
                    others = ["2", "1", "6"]
                else:
                    continue
                for op in others:
                    if op != pn:
                        out.append(c_pins.get(op, {}).get("net", ""))
            else:
                for op, oi in c_pins.items():
                    if op != pn:
                        out.append(oi.get("net", ""))
        seen: set[str] = set()
        res: list[str] = []
        for n in out:
            if n and n != "NC" and not is_ground_net(n) and n not in seen:
                seen.add(n)
                res.append(n)
        return res

    # =========================================================================
    # Interface-relevance & multi-function chip channel filtering helpers
    # =========================================================================
    _CTRL_NAME_RE = re.compile(
        r"(?:^|[_\W])("
        r"EN|ENABLE|SHDN|SD_?|STBY|STANDBY|SLEEP|WAKE|WAKEUP|VEN|FORCEOFF|FORCEON|"
        r"RST|RESET|RSTB|RESETB|NRST|MRST|PWDN|PDN|PD#|"
        r"MODE|SEL\d?|CFG|BOOT|TEST|INT|IRQ|INTB|ALERT|FAULT|PGOOD|HPD|OE|NOE|SUSPEND#?|"
        r"CS#?|SCL|SDA|SMB|MDC|MDIO|GPIO\d*|SI\d|SO\d|SPI\w*|ACT#|WP#|HOLD#|RDY|READY|PWRDN"
        r")(?:$|[_\W\d#])",
        re.I,
    )

    @classmethod
    def _pin_is_ctrl(cls, pname: str, net: str = "") -> bool:
        nm = str(pname or "").upper()
        un = str(net or "").upper()
        # AUX/SBU data pairs sometimes carry SCL/SDA pin names (e.g. ASW3742 SCL/SDA = DP AUX)
        if re.match(r"^(SCL|SDA)(\d+|_[AB])?$", nm) and any(k in un for k in ("AUX", "SBU")):
            return False
        if cls._CTRL_NAME_RE.search(nm):
            return True
        if re.search(r"(?:^|[_\W])(EN|RST|RESET|SHDN|PWDN|FORCEOFF|SEL\d?)(?:$|[_\W\d])", un):
            return True
        return False

    @staticmethod
    def _pin_is_power(pinfo: dict[str, Any], net: str, board: dict[str, Any]) -> bool:
        if not net or net == "NC" or is_ground_net(net):
            return False
        if str(pinfo.get("type", "")).lower() == "power":
            return True
        nm = str(pinfo.get("name") or "").upper()
        if re.match(r"^(VCC\w*|VDD\w*|VDDA\w*|VDDIO\w*|AVDD\w*|DVDD\w*|IOVDD\w*|VIN\w*|VBAT\w*|VBUS\w*|VCONN\w*|VPP|VREF\w*|REG_OUT|V5|V3|V33|V18|V12|VIO\w*|VM)$", nm):
            return True
        deg = sum(len(v) for v in board["nets"].get(net, {}).values())
        un = net.upper()
        if is_any_power_net(net, deg) and not re.search(r"(EN|CTRL|FAULT|SENSE|DET|STATUS|OK|PG|RST|RESET)$", un):
            return True
        if re.match(r"^(\+?\d+V\d*|\+V|VBUS|VBAT|VCC|VDD)", un):
            return True
        return False

    @classmethod
    def _ctrl_role(cls, pname: str, net: str = "") -> str | None:
        if not cls._pin_is_ctrl(pname, net):
            return None
        pn = str(pname or "").upper()
        if re.search(r"(RST|RESET|NRST|MRST|PWDN|PDN|PD#)", pn):
            return "reset"
        if re.search(r"(FORCEOFF|FORCEON|SHDN|SD_?$|STBY|STANDBY|SLEEP|WAKE|WAKEUP|VEN|SUSPEND|^EN$|ENABLE|^EN\d|_EN|OE|NOE)", pn):
            return "enable"
        if re.search(r"(INT|IRQ|ALERT|FAULT|PGOOD|HPD|RDY|READY)", pn):
            return "irq"
        if re.search(r"(MODE|SEL|CFG|BOOT|TEST|ADDR|STRAP)", pn):
            return "mode"
        if re.search(r"(SCL|SDA|SMB|MDC|MDIO|SPI|CS#?|SCK|SI\d|SO\d|ACT#|SI\d)", pn):
            return "config"
        return "control"

    @staticmethod
    def _is_level_translator(comp: dict[str, Any]) -> bool:
        pins = comp.get("pins", {})
        if len(pins) > 40 or len(pins) < 4:
            return False
        u = f"{comp.get('value', '')} {comp.get('description', '')}".upper()
        keys = ["RS0104", "RS0204", "74LVC", "74HC", "74AUP", "74AXP", "TXB", "TXS", "PCA9306",
                "LSF", "SN74", "LEVEL", "VOLTAGE-LEVEL", "SHIFTER", "TRANSLATOR"]
        return any(k in u for k in keys)

    @staticmethod
    def _channel_groups(comp: dict[str, Any]) -> tuple[str, dict[str, set[str]], set[str]] | None:
        """Identify multi-port / multi-channel pin groups on a bridge chip.

        Returns (kind, groups, common_pins) or None:
          - ("mux",  {"A": {...}, "B": {...}}, common)          A/B selectable port groups (ASW3742 etc.)
          - ("hub",  {"0": {...}, "1": {...}, ...}, common)     repeated downstream port pairs (DMn/DPn)
          - ("chan", {"1": {...}, "2": {...}}, common)          multi-channel level translators (A1/B1 pairs)
        """
        pins = comp.get("pins", {})
        if not pins:
            return None
        # 1) Mux A/B groups
        ga, gb = set(), set()
        for pn, pi in pins.items():
            nm = str(pi.get("name") or pn).upper()
            if re.search(r"^(HPD|CEC)", nm):
                continue  # per-port status/CEC sideband, not part of the high-speed channel group
            if re.search(r"(?:[+-]|_)A$", nm):
                ga.add(pn)
            elif re.search(r"(?:[+-]|_)B$", nm):
                gb.add(pn)
        if len(ga) >= 2 and len(gb) >= 2:
            return ("mux", {"A": ga, "B": gb}, set(pins.keys()) - ga - gb)
        # 2) Hub repeated DMn/DPn pairs
        hub: dict[str, set[str]] = {}
        for pn, pi in pins.items():
            nm = str(pi.get("name") or pn).upper()
            m = re.match(r"^(?:DM|DP|DN|D)(\d+)[+-]?$", nm)
            if m:
                hub.setdefault(m.group(1), set()).add(pn)
        hub_pairs = {k: v for k, v in hub.items() if len(v) >= 2}
        if len(hub_pairs) >= 3:
            used = set().union(*hub_pairs.values())
            return ("hub", hub_pairs, set(pins.keys()) - used)
        # 3) Multi-channel level translator A1..An / B1..Bn
        chans: dict[str, set[str]] = {}
        for pn, pi in pins.items():
            nm = str(pi.get("name") or pn).upper()
            m = re.match(r"^[AB](\d+)$", nm)
            if m:
                chans.setdefault(m.group(1), set()).add(pn)
        if len(chans) >= 2:
            used = set().union(*chans.values())
            return ("chan", chans, set(pins.keys()) - used)
        return None

    def _probe_data_reaches_soc(self, start_net: str, exclude_refs: set[str], board: dict[str, Any]) -> bool:
        """BFS across 2-pin passives / common-mode chokes only; returns True if SoC/PMIC is directly reachable
        without passing through another bridge IC."""
        comps = board["components"]
        nets = board["nets"]
        roles = board["roles"]
        soc_ref = board["socRef"]
        pmic_refs = set(board["pmicRefs"])
        hosts = ([soc_ref] if soc_ref else []) + list(pmic_refs)
        queue = [start_net]
        visited = {start_net}
        while queue:
            cur = queue.pop(0)
            for host in hosts:
                if host and host in nets.get(cur, {}):
                    return True
            for r, rpins in nets.get(cur, {}).items():
                if r in exclude_refs:
                    continue
                role = roles.get(r)
                c_pins = comps.get(r, {}).get("pins", {})
                if role in {"res", "cap", "bead", "ind", "short", "fuse"} and len(c_pins) == 2:
                    if role in {"res", "cap"} and self._is_pullup_resistor_to_rail(r, cur, comps, nets):
                        continue
                    for op, oi in c_pins.items():
                        on = oi.get("net", "")
                        if on and on not in visited and not is_ground_net(on) and on != "NC":
                            visited.add(on)
                            queue.append(on)
                elif role == "cm_choke" and len(c_pins) == 4 and rpins:
                    out_p = self._choke_partner_pin(c_pins, rpins[0])
                    if out_p and out_p in c_pins:
                        on = c_pins[out_p].get("net", "")
                        if on and on not in visited and not is_ground_net(on) and on != "NC":
                            visited.add(on)
                            queue.append(on)
        return False

    @staticmethod
    def _parse_voltage(net: str) -> str:
        u = (net or "").upper()
        m = re.search(r"(\d{1,2})V(\d)", u)
        if m:
            return f"{m.group(1)}.{m.group(2)}V"
        m = re.search(r"(\d{1,2})[P.](\d)V", u)
        if m:
            return f"{m.group(1)}.{m.group(2)}V"
        m = re.search(r"(\d{1,2})V", u)
        if m:
            return f"{m.group(1)}V"
        if "VBUS" in u:
            return "5V"
        if "VBAT" in u:
            return "VBAT"
        return ""

    def _fixed_level_note(self, net: str, board: dict[str, Any], exclude_refs: tuple[str, ...] = ()) -> tuple[str, str] | None:
        comps = board["components"]
        nets = board["nets"]
        roles = board["roles"]
        # A strap is only "fixed" when nothing active / external shares the net (no MOSFET, bridge, connector, SoC, regulator)
        for r in nets.get(net, {}):
            if r in exclude_refs:
                continue
            if roles.get(r) in {"mosfet", "bridge_ic", "connector", "soc", "pmic", "regulator", "switch",
                               "transformer", "diode", "esd_diode", "esd_array", "crystal", "fuse", "mechanical"}:
                return None
        for r, rpins in nets.get(net, {}).items():
            if roles.get(r) != "res":
                continue
            c_pins = comps.get(r, {}).get("pins", {})
            if len(c_pins) != 2:
                continue
            other = [oi.get("net", "") for op, oi in c_pins.items() if oi.get("net") != net]
            if not other:
                continue
            on = other[0]
            if is_ground_net(on):
                return ("fixed_low", f"{r} ({comps[r].get('value', '')}) 下拉至 GND")
            deg = sum(len(v) for v in nets.get(on, {}).values())
            if is_global_power_rail(on, deg) or is_any_power_net(on, deg):
                return ("fixed_high", f"{r} ({comps[r].get('value', '')}) 上拉至 {on}")
        return None

    def _trace_bridge_upstream(
        self,
        bref: str,
        expanded_bridges: set[str],
        conn_refs: list[str],
        board: dict[str, Any],
        visited_pages: set[str],
        middle_chips: dict[str, dict[str, Any]],
        esd_blocks: dict[str, dict[str, Any]],
        gpio_summary: list[dict[str, Any]],
        seen_gpios: set[str],
        add_erc: Any,
        entry_pins_by_chip: dict[str, set[str]] | None = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Trace upstream pins of an intermediate Bridge/Hub/PHY/Controller IC back to SoC, Regulators, Crystals, or upstream Bridges.

        Interface-relevance rules:
        - Multi-port chips (Mux A/B groups, Hub DMn/DPn ports, multi-channel translators An/Bn) only trace the
          port/channel actually entered by the currently selected interface (+ common/uplink pins).
        - Control/config/reset pins only trace to SoC/PMIC GPIO (never hop sideways into a neighbouring bridge).
        - Power pins are handled as supply rails only (never treated as GPIO control signals).
        - Data pins that directly reach SoC suppress sibling bridge-hops (prevents Hub other downstream ports
          pulling in other interfaces' chips).
        """
        comps = board["components"]
        nets = board["nets"]
        roles = board["roles"]
        pagemap = board["pagemap"]
        soc_ref = board["socRef"]
        pmic_refs = set(board["pmicRefs"])

        bcomp = comps.get(bref, {})
        bpins = bcomp.get("pins", {})
        up_lanes: list[dict[str, Any]] = []
        newly_found_bridges: list[str] = []
        seen_up_nets: set[str] = set()

        # ---- channel / port group filtering for multi-function chips ----
        entry_pins = set(entry_pins_by_chip.get(bref, set())) if entry_pins_by_chip else set()
        skip_pins: set[str] = set()
        cg = self._channel_groups(bcomp)
        if cg and entry_pins:
            gkind, groups, common = cg
            if gkind == "mux":
                hit_groups = {g for g, ps in groups.items() if ps & entry_pins}
                if len(hit_groups) == 1:
                    active = next(iter(hit_groups))
                    allowed = set(groups[active]) | set(common)
                    for g, ps in groups.items():
                        if g != active:
                            skip_pins |= ps
                    _ = allowed
            elif gkind == "hub":
                hit_ch = {ch for ch, ps in groups.items() if ps & entry_pins}
                if hit_ch:
                    uplink = set(groups.get("0", set()))
                    for ch, ps in groups.items():
                        if any(re.search(r"(UP|UPSTREAM|UPLINK)", str(bpins.get(p, {}).get("name", "")).upper()) for p in ps):
                            uplink |= ps
                    allowed = set(common) | uplink
                    for ch in hit_ch:
                        allowed |= groups[ch]
                    skip_pins = set(bpins.keys()) - allowed
            elif gkind == "chan":
                hit_ch = {ch for ch, ps in groups.items() if ps & entry_pins}
                if hit_ch:
                    allowed = set(common)
                    for ch in hit_ch:
                        allowed |= groups[ch]
                    skip_pins = set(bpins.keys()) - allowed

        # ---- classify pins first ----
        pin_rows = sorted(bpins.items(), key=lambda x: pin_sort_key(x[0]))
        power_pin_ids: set[str] = set()
        ctrl_pin_ids: set[str] = set()
        probe_data_pins: list[tuple[str, str]] = []
        for pn, pinfo in pin_rows:
            net = pinfo.get("net", "NC")
            pname = pinfo.get("name", pn) or pn
            if not net or net == "NC" or is_ground_net(net):
                continue
            if self._pin_is_power(pinfo, net, board):
                power_pin_ids.add(pn)
            elif self._pin_is_ctrl(pname, net):
                ctrl_pin_ids.add(pn)
            elif pn not in skip_pins:
                probe_data_pins.append((pn, net))

        data_soc_pins: set[str] = set()
        exclude_set = {bref} | set(expanded_bridges) | set(conn_refs)
        for pn, net in probe_data_pins:
            if self._probe_data_reaches_soc(net, exclude_set, board):
                data_soc_pins.add(pn)

        for pn, pinfo in pin_rows:
            net = pinfo.get("net", "NC")
            pname = pinfo.get("name", pn) or pn
            if not net or net == "NC" or is_ground_net(net) or net in seen_up_nets:
                continue
            if any(r in nets.get(net, {}) for r in conn_refs):
                continue

            # Crystal attached to bridge IC
            for r in nets.get(net, {}):
                if roles.get(r) == "crystal":
                    middle_chips[bref]["crystal"] = f"{r} · {comps[r].get('value', 'XTAL')}"
                    seen_up_nets.add(net)
                    break
            if net in seen_up_nets:
                continue

            # ---- 1) Power pins: supply rail only ----
            if pn in power_pin_ids:
                seen_up_nets.add(net)
                net_deg = sum(len(v) for v in nets.get(net, {}).values())
                if not is_global_power_rail(net, net_deg):
                    pwr_ln = self._trace_power_net(
                        f"up_{bref}_pwr_{len(up_lanes)+1}",
                        net,
                        f"{bref}.{pn} ({pname})",
                        f"{bref} 供电 ({net})",
                        board,
                        visited_pages,
                        middle_chips,
                        gpio_summary,
                        seen_gpios,
                        add_erc,
                    )
                    if pwr_ln.get("regulator") or pwr_ln.get("socPin"):
                        pwr_ln["targetBridgeRef"] = bref
                        pwr_ln["bridgeLeftPin"] = f"Pin {pn} ({pname})"
                        up_lanes.append(pwr_ln)
                continue

            # ---- 2) Control / config / reset pins: only trace to SoC/PMIC GPIO ----
            if pn in ctrl_pin_ids:
                seen_up_nets.add(net)
                ctrl_tr = self._trace_control_to_soc(net, {bref} | set(conn_refs), board, visited_pages)
                if not ctrl_tr:
                    continue
                hit_soc = ctrl_tr["socPin"]
                role = self._ctrl_role(pname, net) or "control"
                gpio_tag = ctrl_tr["gpioTag"]
                sub_map = {
                    "enable": f"{bref} 使能/电源控制",
                    "reset": f"{bref} 硬件复位 (RST)",
                    "irq": f"{bref} 中断/状态上报",
                    "mode": f"{bref} 模式/通道选择",
                    "config": f"{bref} 配置总线 ({pname})",
                }
                sub = sub_map.get(role, f"{bref} 控制引脚")
                lane_id = f"up_{bref}_{len(up_lanes)+1}"
                lcol = "amber" if role in ("enable", "reset") else ("green" if role == "mode" else "purple")
                gpio_pill = {
                    "gpio": gpio_tag,
                    "ball": hit_soc["ball"],
                    "net": hit_soc["net"],
                    "label": f"{gpio_tag} ({hit_soc['ball']}) · {hit_soc['net']}",
                    "sublabel": sub,
                }
                if gpio_tag not in seen_gpios:
                    seen_gpios.add(gpio_tag)
                    gpio_summary.append({
                        "gpio": gpio_tag,
                        "ball": hit_soc["ball"],
                        "net": hit_soc["net"],
                        "targetNet": net,
                        "role": sub,
                        "detail": f"{hit_soc['hostRef']}.{hit_soc['ball']} → {bref}.{pn} ({pname})",
                        "laneId": lane_id,
                        "color": lcol,
                    })
                up_lanes.append({
                    "id": lane_id,
                    "category": "gpio" if role in ("enable", "reset", "mode") else "ctrl",
                    "color": lcol,
                    "polarity": None,
                    "targetBridgeRef": bref,
                    "bridgeLeftPin": f"Pin {pn} ({pname})",
                    "netRight": net,
                    "upstreamBridge": None,
                    "socPin": hit_soc,
                    "inlinePassives": ctrl_tr.get("passives", []),
                    "shifter": ctrl_tr.get("shifter"),
                    "gpioPill": gpio_pill,
                    "ctrlRole": role,
                    "ctrlName": pname,
                })
                continue

            # ---- 3) Unselected channels of multi-port/multi-channel chip ----
            if pn in skip_pins:
                continue

            # ---- 4) Data / normal signal pins ----
            queue: list[tuple[str, list[dict[str, Any]]]] = [(net, [])]
            visited = {net}
            hit_soc = None
            hit_up_bridge = None
            hit_passives: list[dict[str, Any]] = []
            blocked_by_sibling = False

            while queue:
                cur_net, passives = queue.pop(0)
                for host_ref in ([soc_ref] if soc_ref else []) + list(pmic_refs):
                    if host_ref and host_ref in nets.get(cur_net, {}):
                        ball = nets[cur_net][host_ref][0]
                        hpname = comps[host_ref]["pins"].get(ball, {}).get("name", ball)
                        hit_soc = {"hostRef": host_ref, "ball": ball, "pinName": hpname, "net": cur_net}
                        hit_passives = passives
                        break
                if hit_soc:
                    break

                for r, rpins in nets.get(cur_net, {}).items():
                    if r == bref or r in expanded_bridges or r in conn_refs:
                        continue
                    if roles.get(r) in {"bridge_ic", "transformer"}:
                        if data_soc_pins:
                            # This chip has sibling data pins directly reaching the SoC; a bridge hit on another
                            # pin is a bypass/downstream peripheral (e.g. Hub other ports) -> ignore.
                            blocked_by_sibling = True
                            break
                        up_p_name = comps[r]["pins"].get(rpins[0], {}).get("name", rpins[0])
                        p_a = signal_polarity(pname) or signal_polarity(net)
                        p_b = signal_polarity(up_p_name) or signal_polarity(cur_net)
                        if p_a and p_b and p_a != p_b:
                            add_erc(
                                "diff.polarity_swap",
                                "warning",
                                f"差分极性反接交叉: {bref}.{pname} ({p_a}) ↔ {r}.{up_p_name} ({p_b})",
                                f"{bref} 引脚 {pname} 与对端芯片 {r} 引脚 {up_p_name} (网络 {cur_net}) 正负极性交叉连接，请确认芯片是否支持自动极性翻转 (Auto-Polarity)。",
                                target_ref=r,
                                target_net=cur_net,
                            )
                        if entry_pins_by_chip is not None:
                            entry_pins_by_chip.setdefault(r, set()).add(rpins[0])
                        hit_up_bridge = {"refdes": r, "pin": rpins[0], "pinName": up_p_name, "net": cur_net}
                        hit_passives = passives
                        if r not in newly_found_bridges:
                            newly_found_bridges.append(r)
                        break
                if hit_up_bridge or blocked_by_sibling:
                    break
                if len(passives) >= 2:
                    continue

                for r, rpins in nets.get(cur_net, {}).items():
                    if r == bref:
                        continue
                    r_role = roles.get(r)
                    c_pins = comps.get(r, {}).get("pins", {})
                    if r_role in {"res", "cap", "bead", "ind", "short"} and len(c_pins) == 2:
                        if r_role in {"res", "cap"} and self._is_pullup_resistor_to_rail(r, cur_net, comps, nets):
                            continue
                        for op, oinfo in c_pins.items():
                            onet = oinfo.get("net", "")
                            if onet and onet not in visited and not is_ground_net(onet) and onet != "NC":
                                visited.add(onet)
                                queue.append((onet, passives + [{"refdes": r, "kind": r_role, "value": comps[r].get("value", "")}]))
                    elif r_role == "cm_choke" and len(c_pins) == 4:
                        out_p = self._choke_partner_pin(c_pins, rpins[0])
                        if out_p and out_p in c_pins:
                            onet = c_pins[out_p].get("net", "")
                            if onet and onet not in visited and not is_ground_net(onet) and onet != "NC":
                                visited.add(onet)
                                queue.append((onet, passives + [{"refdes": r, "kind": "cm_choke", "value": comps[r].get("value", "")}]))

            shifter_b = None
            # UART/RS485 transceiver data lines may pass through single-gate buffers/isolators (e.g. 74AHCT1G125 A->Y)
            # before reaching SoC; do not let sibling bridge suppression hide those receive/direction channels.
            if (not hit_soc or blocked_by_sibling or hit_up_bridge) and self._is_uart_transceiver_chip(bref, comps):
                ctrl_tr_b = self._trace_control_to_soc(net, {bref} | set(conn_refs), board, visited_pages)
                if ctrl_tr_b and ctrl_tr_b.get("socPin"):
                    hit_soc = ctrl_tr_b["socPin"]
                    hit_passives = ctrl_tr_b.get("passives", [])
                    shifter_b = ctrl_tr_b.get("shifter")
                    hit_up_bridge = None
                    blocked_by_sibling = False
                elif blocked_by_sibling:
                    continue
            if blocked_by_sibling:
                continue

            shifter = shifter_b
            if not hit_soc and not hit_up_bridge:
                ctrl_tr = self._trace_control_to_soc(net, {bref} | set(conn_refs), board, visited_pages)
                if ctrl_tr:
                    hit_soc = ctrl_tr["socPin"]
                    shifter = ctrl_tr.get("shifter")
                    hit_passives = ctrl_tr.get("passives", [])

            if not hit_soc and not hit_up_bridge:
                continue

            seen_up_nets.add(net)
            lane_id = f"up_{bref}_{len(up_lanes)+1}"
            pol = signal_polarity(net) or (signal_polarity(hit_soc["net"]) if hit_soc else None)
            u_sig = f"{pname} {net}".upper()
            is_uart_b = self._is_uart_transceiver_chip(bref, comps)
            cat = ("ctrl" if is_uart_b else ("diff" if pol or any(k in u_sig for k in ["DSI", "CSI", "RGMII", "GBE_TX", "GBE_RX"]) or re.search(r"(?:^|[_\W])(?:DP\d|DM\d|TX\d[PN]?|RX\d[PN]?)(?:$|[_\W])", u_sig) else "ctrl"))
            col = "blue" if cat == "diff" else "purple"

            gpio_pill = None
            if hit_soc:
                gpio_tag = extract_gpio_tag(hit_soc["pinName"], hit_soc["net"])
                mux_f = extract_mux_func(hit_soc["pinName"], hit_soc["net"])
                if gpio_tag and (not pol or is_uart_b):
                    if not is_uart_b and (gpio_tag.startswith("GPIO") or "PWM" in mux_f):
                        cat = "ctrl" if ("INT" in u_sig or "IRQ" in u_sig or "SCL" in mux_f or "SDA" in mux_f) else "gpio"
                        col = "green" if cat == "gpio" else "purple"
                    role_txt = (
                        "串口数据" if (is_uart_b or "UART" in mux_f) else
                        ("桥片中断/HPD上报" if ("INT" in u_sig or "IRQ" in u_sig) else
                         ("桥片硬件复位 (RST)" if "RST" in u_sig else
                          ("I2C 配置总线" if ("SCL" in mux_f or "SDA" in mux_f or "SCL" in u_sig or "SDA" in u_sig) else f"{bref} 控制引脚")))
                    )
                    gpio_pill = {
                        "gpio": gpio_tag,
                        "ball": hit_soc["ball"],
                        "net": hit_soc["net"],
                        "label": f"{gpio_tag} ({hit_soc['ball']}) · {hit_soc['net']}",
                        "sublabel": role_txt,
                    }
                    if gpio_tag not in seen_gpios and (not is_uart_b or gpio_tag.startswith("GPIO")):
                        seen_gpios.add(gpio_tag)
                        gpio_summary.append({
                            "gpio": gpio_tag,
                            "ball": hit_soc["ball"],
                            "net": hit_soc["net"],
                            "targetNet": net,
                            "role": role_txt,
                            "detail": f"{hit_soc['hostRef']}.{hit_soc['ball']} → {bref}.{pn} ({pname})",
                            "laneId": lane_id,
                            "color": col,
                        })

            up_lanes.append({
                "id": lane_id,
                "category": cat,
                "color": col,
                "polarity": pol,
                "targetBridgeRef": bref,
                "bridgeLeftPin": f"Pin {pn} ({pname})",
                "netRight": net,
                "upstreamBridge": hit_up_bridge,
                "socPin": hit_soc,
                "inlinePassives": hit_passives,
                "shifter": shifter,
                "gpioPill": gpio_pill,
            })

        return up_lanes, newly_found_bridges

    def _enrich_middle_chips(
        self,
        middle_chips: dict[str, dict[str, Any]],
        lanes: list[dict[str, Any]],
        upstream_lanes: list[dict[str, Any]],
        board: dict[str, Any],
        conn_refs: list[str],
        visited_pages: set[str],
        gpio_summary: list[dict[str, Any]],
        seen_gpios: set[str],
        add_erc: Any,
    ) -> None:
        """Prune unrelated bridge chips, attach interface-relevant channels, supplies and BSP control pins."""
        comps = board["components"]

        def parse_pin(txt: Any) -> tuple[str, str]:
            m = re.match(r"Pin\s+(\S+)\s*\((.+)\)", str(txt or ""))
            return (m.group(1), m.group(2)) if m else ("", str(txt or ""))

        # 1) Reachability from directly-connected bridge chips
        direct: list[str] = []
        for ln in lanes:
            br = ln.get("bridgeRef")
            if br and br in middle_chips and br not in direct:
                direct.append(br)
        adj: dict[str, set[str]] = defaultdict(set)
        for ln in upstream_lanes:
            a = ln.get("targetBridgeRef")
            b = (ln.get("upstreamBridge") or {}).get("refdes")
            if a and b:
                adj[a].add(b)
        hop: dict[str, int] = {}
        dq: deque[str] = deque()
        for r in direct:
            hop[r] = 0
            dq.append(r)
        while dq:
            a = dq.popleft()
            for b in adj.get(a, ()):
                if b in middle_chips and b not in hop:
                    hop[b] = hop[a] + 1
                    dq.append(b)
        if direct:
            for r in list(middle_chips.keys()):
                if r not in hop:
                    middle_chips.pop(r, None)

        # 2) Per-chip related channels, supplies, control pins and BSP notes
        for ref, mc in middle_chips.items():
            mc["hop"] = hop.get(ref, 0)
            rel: list[dict[str, Any]] = []
            seen_rel: set[tuple[str, str]] = set()
            for ln in lanes:
                if ln.get("bridgeRef") != ref:
                    continue
                pn, pname = parse_pin(ln.get("bridgeRightPin"))
                key = (pn, "downstream")
                if key in seen_rel or not pn:
                    continue
                seen_rel.add(key)
                rel.append({
                    "pin": pn, "pinName": pname, "net": ln.get("netRight"),
                    "signal": ln.get("connSignal"), "direction": "downstream",
                    "pinLabel": ln.get("connSignal") or pname, "color": ln.get("color") or "blue",
                })
            for ln in upstream_lanes:
                if ln.get("targetBridgeRef") != ref or ln.get("ctrlRole"):
                    continue
                if ln.get("category") == "power" and ln.get("regulator"):
                    continue
                pn, pname = parse_pin(ln.get("bridgeLeftPin"))
                key = (pn, "upstream")
                if key in seen_rel or not pn:
                    continue
                seen_rel.add(key)
                dest = ln.get("netRight")
                if ln.get("socPin"):
                    dest = ln["socPin"].get("pinName") or dest
                elif ln.get("upstreamBridge"):
                    ub = ln["upstreamBridge"]
                    dest = f"{ub.get('refdes')}.{ub.get('pinName')}"
                rel.append({
                    "pin": pn, "pinName": pname, "net": ln.get("netRight"),
                    "signal": dest, "direction": "upstream",
                    "pinLabel": dest, "color": ln.get("color") or "purple",
                })
            mc["relatedPins"] = rel
            mc["relatedCount"] = len(rel)
            total_sig = 0
            for pn, pi in comps.get(ref, {}).get("pins", {}).items():
                net = pi.get("net", "NC")
                if not net or net == "NC" or is_ground_net(net):
                    continue
                if self._pin_is_power(pi, net, board):
                    continue
                total_sig += 1
            mc["totalSignalPins"] = total_sig
            mc["multiFunction"] = bool(total_sig > len(rel) + 2)

            supplies, controls, notes = self._analyze_chip_power_control(
                ref, board, visited_pages, middle_chips, gpio_summary, seen_gpios, add_erc
            )
            mc["supplies"] = supplies
            mc["controlPins"] = controls
            mc["bspNotes"] = notes
            mc["bspCritical"] = bool(
                any(c.get("state") == "gpio" and c.get("role") in ("enable", "reset", "mode") for c in controls)
                or any(s.get("railType") == "controlled" and s.get("enGpio") for s in supplies)
            )

        order = sorted(middle_chips.keys(), key=lambda r: (hop.get(r, 0), r))
        ordered = {r: middle_chips[r] for r in order}
        middle_chips.clear()
        middle_chips.update(ordered)

    def _analyze_chip_power_control(
        self,
        ref: str,
        board: dict[str, Any],
        visited_pages: set[str],
        middle_chips: dict[str, dict[str, Any]],
        gpio_summary: list[dict[str, Any]],
        seen_gpios: set[str],
        add_erc: Any,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
        """Collect supplies and GPIO-controlled enable/reset/mode/irq pins for one bridge chip."""
        comps = board["components"]
        nets = board["nets"]
        roles = board["roles"]
        comp = comps.get(ref, {})
        pins = comp.get("pins", {})
        supplies: list[dict[str, Any]] = []
        controls: list[dict[str, Any]] = []
        notes: list[str] = []

        for pn, pi in sorted(pins.items(), key=lambda x: pin_sort_key(x[0])):
            pname = str(pi.get("name") or pn)
            net = pi.get("net", "NC")
            if not net or net == "NC" or is_ground_net(net):
                continue

            if self._pin_is_power(pi, net, board):
                s = {
                    "pin": pn, "pinName": pname, "net": net,
                    "voltage": self._parse_voltage(net),
                    "railType": "global", "regulator": None, "enGpio": None, "note": "",
                }
                deg = sum(len(v) for v in nets.get(net, {}).values())
                if not is_global_power_rail(net, deg):
                    reg_hit = None
                    for rref, rpins in nets.get(net, {}).items():
                        if roles.get(rref) != "regulator":
                            continue
                        r_names = [str(comps[rref]["pins"].get(x, {}).get("name", "")).upper() for x in rpins]
                        if r_names and all("IN" in n for n in r_names if n):
                            continue
                        reg_hit = rref
                        break
                    if reg_hit:
                        rinfo = self._extract_regulator_details(reg_hit, net, board, visited_pages, add_erc, "")
                        s["railType"] = "controlled"
                        s["regulator"] = {
                            "refdes": rinfo.get("refdes"), "partName": rinfo.get("partName"),
                            "kind": rinfo.get("kind"), "vinNet": rinfo.get("vinNet"), "enNet": rinfo.get("enNet"),
                        }
                        if rinfo.get("enNet"):
                            tr = self._trace_control_to_soc(rinfo["enNet"], {reg_hit}, board, visited_pages)
                            if tr:
                                s["enGpio"] = {
                                    "gpio": tr["gpioTag"], "ball": tr["socPin"]["ball"],
                                    "net": tr["socPin"]["net"], "shifter": tr.get("shifter"),
                                }
                    else:
                        s["railType"] = "rail"
                supplies.append(s)
                continue

            role = self._ctrl_role(pname, net)
            if not role:
                continue
            c = {
                "pin": pn, "pinName": pname, "net": net, "role": role,
                "gpio": None, "ball": None, "state": "unresolved",
                "via": [], "shifter": None, "note": "", "socDisplay": None, "gpioNum": None,
            }
            tr = self._trace_control_to_soc(net, {ref}, board, visited_pages)
            if tr:
                c["state"] = "gpio"
                spn_tr = tr["socPin"].get("pinName", "")
                snet_tr = tr["socPin"].get("net", "")
                c["socDisplay"] = clean_soc_pin_display(spn_tr, snet_tr)
                c["gpio"] = extract_gpio_number(spn_tr, snet_tr) or tr["gpioTag"]
                gnum_c = extract_gpio_number(spn_tr, snet_tr)
                if gnum_c:
                    c["gpioNum"] = gpio_linux_number(gnum_c)
                c["ball"] = tr["socPin"]["ball"]
                c["via"] = tr.get("passives", [])
                c["shifter"] = tr.get("shifter")
                # record into gpio_summary for the side panel
                tag = tr["gpioTag"]
                if tag and tag not in seen_gpios and ("GPIO" in tag or "PWM" in tag or "RST" in tag or tag.startswith("GBE") or tag.startswith("UART") or tag.startswith("SCL") or tag.startswith("SDA")):
                    seen_gpios.add(tag)
                    gpio_summary.append({
                        "gpio": tag,
                        "ball": tr["socPin"]["ball"],
                        "net": tr["socPin"]["net"],
                        "targetNet": net,
                        "role": f"{ref} {pname} ({role})",
                        "detail": f"{tr['socPin']['hostRef']}.{tr['socPin']['ball']} → {ref}.{pn} ({pname})",
                        "laneId": "",
                        "color": "amber" if role in ("enable", "reset") else "purple",
                    })
            else:
                fl = self._fixed_level_note(net, board, (ref,))
                if fl:
                    c["state"], c["note"] = fl
                else:
                    # Describe what shares this non-SoC net (external connector, peer IC pins, pull-up resistor)
                    peers_c = nets.get(net, {})
                    ext_notes: list[str] = []
                    conns_n = [cr for cr in peers_c if cr != ref and roles.get(cr) == "connector"]
                    if conns_n:
                        ext_notes.append(f"接至外部接口 {conns_n[0]}")
                    peer_ics: list[str] = []
                    for cr, cps in peers_c.items():
                        if cr == ref or roles.get(cr) not in ("bridge_ic", "regulator"):
                            continue
                        for cp in cps:
                            pn_nm = str(comps.get(cr, {}).get("pins", {}).get(cp, {}).get("name") or cp)
                            peer_ics.append(f"{cr}({pn_nm})")
                    if peer_ics:
                        ext_notes.append("共线 " + "/".join(peer_ics[:2]))
                    for rr, rps in peers_c.items():
                        if roles.get(rr) != "res" or len(comps.get(rr, {}).get("pins", {})) != 2:
                            continue
                        oh_rr = parse_res_ohm(comps[rr].get("value", ""))
                        other_nets = [oi.get("net", "") for op, oi in comps[rr]["pins"].items() if oi.get("net") != net]
                        if other_nets:
                            on_rr = other_nets[0]
                            deg_rr = sum(len(v) for v in nets.get(on_rr, {}).values())
                            if is_ground_net(on_rr) and (oh_rr is None or oh_rr >= 1000):
                                ext_notes.append(f"{rr} 下拉")
                            elif (is_any_power_net(on_rr, deg_rr) or is_global_power_rail(on_rr, deg_rr)) and (oh_rr is None or oh_rr >= 1000):
                                ext_notes.append(f"{rr} 上拉")
                    c["note"] = " · ".join(ext_notes[:3]) or "外部独立网络"
            controls.append(c)

        # ---- BSP hints ----
        for s in supplies:
            if s["railType"] == "controlled" and s.get("regulator"):
                rg = s["regulator"]
                note = f"供电 {s['net']} 受 {rg.get('refdes')}（{rg.get('kind')}）控制"
                if s.get("enGpio"):
                    note += f"，使能 EN 由 {s['enGpio']['gpio']} ({s['enGpio']['ball']}) 控制"
                notes.append(note)
            else:
                volts = f" ({s['voltage']})" if s.get("voltage") else ""
                notes.append(f"供电 {s['net']}{volts}（{'常供/PMIC 主干' if s['railType'] == 'global' else '板级电源分配'}）")
        for c in controls:
            if c["state"] == "gpio" and c["role"] in ("enable", "reset"):
                via = f" 经 {c['shifter'].get('label', '')}" if c.get("shifter") else ""
                notes.append(f"{c['pinName']}（{c['role']}）由 {c['gpio']} (Ball {c['ball']}) 控制{via}，BSP 需配置该 GPIO")
            elif c["state"] == "gpio" and c["role"] == "mode":
                via = f" 经 {c['shifter'].get('label', '')}" if c.get("shifter") else ""
                notes.append(f"{c['pinName']}（模式/通道选择）由 {c['gpio']} (Ball {c['ball']}) 控制{via}，BSP 需按接口功能配置该 GPIO")
            elif c["state"] == "gpio" and c["role"] == "irq":
                notes.append(f"{c['pinName']}（中断）→ {c['gpio']} (Ball {c['ball']})，BSP 需配置中断")
            elif c["state"] == "gpio" and c["role"] == "config":
                notes.append(f"{c['pinName']}（配置总线）→ {c['gpio']} (Ball {c['ball']})")
            elif c["state"] in ("fixed_high", "fixed_low"):
                notes.append(f"{c['pinName']}（{c['role']}）固定电平: {c['note']}")
        # dedupe preserving order
        dedup: list[str] = []
        for n in notes:
            if n not in dedup:
                dedup.append(n)
        return supplies, controls, dedup

    # =========================================================================
    # BSP Engineer Agent — driver bring-up / debug-perspective review
    # =========================================================================
    _BSP_AGENT = {
        "id": "bsp-engineer",
        "name": "BSP 工程师 Agent",
        "role": "驱动调试视角",
        "tagline": "以 BSP 驱动 bring-up / 调试视角呈现关联关系，突出必须特别处理的 PIN 与功能",
        "avatar": "bsp",
    }
    _BSP_BUS_CLASSES = {"spi", "audio", "camera", "i2c", "uart", "sd", "dsi"}
    _BSP_ROLE_LABELS = {
        "regulator-enable": "受控供电使能",
        "chip-enable": "芯片使能",
        "reset": "硬件复位",
        "mode": "模式/通道选择",
        "irq": "中断/状态",
        "backlight-enable": "背光使能 (BL_EN)",
        "pwm": "背光 PWM 调光",
        "config-bus": "配置总线",
        "uart-data": "UART 数据通道",
        "control": "接口控制",
    }
    _BSP_ROLE_MEANINGS = {
        "regulator-enable": "先置有效电平，后级供电才有输出",
        "chip-enable": "不使能则芯片不工作/无输出",
        "reset": "先复位再释放，芯片才应答",
        "mode": "决定信号走哪一路，探测前需先设定",
        "irq": "配为输入/中断，注意触发沿与上拉",
        "backlight-enable": "屏背光供电使能",
        "pwm": "背光亮度 PWM 调光",
        "config-bus": "用于扫描/配置器件（MDIO/I2C）",
        "uart-data": "UART 数据通道（不是 GPIO）",
        "control": "接口控制/状态引脚",
    }
    _BSP_ROLE_SEVERITY = {
        "regulator-enable": "critical",
        "chip-enable": "critical",
        "reset": "critical",
        "backlight-enable": "critical",
        "mode": "warning",
        "irq": "warning",
        "pwm": "info",
        "config-bus": "info",
        "uart-data": "info",
        "control": "info",
    }
    _BSP_PHASE_LABELS = {
        "power": "供电",
        "clock": "时钟/复位",
        "enable": "使能/模式",
        "pinmux": "Pinmux",
        "controller": "控制器驱动",
        "bridge": "桥片/PHY",
        "irq": "中断",
        "verify": "功能验证",
    }
    _BSP_DRIVER_HINTS = {
        "uart": "serial8250 / 8250_dw → /dev/ttyS*；dts 使能对应 uart 节点并配置 pinctrl",
        "i2c": "I2C 控制器驱动（如 i2c-mt65xx）→ /dev/i2c-*；dts 配 clock-frequency，用 i2cdetect 验证",
        "spi": "SPI 控制器驱动（如 spi-mt65xx）；若引脚被当 GPIO 用需在 pinctrl 切回",
        "gbe": "stmmac/eth MAC + PHY（MDIO 扫描）；确认 PHY 地址、复位与时钟",
        "display": "DRM/KMS 显示控制器（eDP/DP TX）+ panel/backlight 节点；关注 HPD 中断与 AUX 通道",
        "dsi": "DRM/KMS MIPI DSI + panel 节点",
        "usb": "xHCI/DWC3 USB 控制器；VBUS 由 regulator/extcon 管理，确认端口与 PHY 模式",
        "pwm": "PWM 控制器 + pwm-backlight；确认极性/周期/占空比",
        "audio": "ASoC（cpu-dai / codec）；确认 MCLK/BCLK/LRCK 时钟与 DAPM 路由",
        "camera": "MIPI CSI + 摄像头电源/复位/I2C 传感器驱动",
        "gpio": "gpiolib / gpio-keys / leds；确认方向、有效电平、上拉与中断触发方式",
        "key": "gpio-keys / PMIC 按键驱动",
        "conn": "连接芯片电源/复位/时钟与固件加载",
        "sd": "MSDC/SDHCI 控制器与 card detect",
    }

    @staticmethod
    def _bsp_pin_class(name: str) -> str:
        n = (name or "").upper().strip()
        if re.match(r"^GPIO[_\d]", n):
            return "gpio"
        if n.startswith("DISP_PWM") or re.match(r"^PWM\d", n):
            return "pwm"
        if re.match(r"^UART\d+_", n):
            return "uart"
        if re.match(r"^(I2C\d+|SCL\d+|SDA\d+)", n):
            return "i2c"
        if re.match(r"^SPI[A-Z]?\d+_", n) or n.startswith("SPI_"):
            return "spi"
        if re.match(r"^(I2S|PCM|TDM)", n):
            return "audio"
        if n.startswith("CMM"):
            return "camera"
        if n.startswith("GBE_"):
            return "gbe"
        if n.startswith("USB"):
            return "usb"
        if n.startswith("EDP") or n.startswith("DP_") or n.startswith("DPAUX"):
            return "display"
        if n.startswith("DSI") or "MIPI" in n:
            return "dsi"
        if n.startswith("CONN_"):
            return "conn"
        if n.startswith("MSDC") or re.match(r"^SDC?\d", n):
            return "sd"
        if n.startswith(("PWRKEY", "SYSRST", "HOMEKEY")):
            return "key"
        return "other"

    @staticmethod
    def _bsp_role_class(role_text: str, pin_name: str = "") -> str:
        rt = (role_text or "").upper()
        r = f"{rt} {str(pin_name or '').upper()}"
        if "背光使能" in r or "BL_EN" in r or "BACKLIGHT" in r:
            return "backlight-enable"
        if "调光" in rt or "PWM" in rt:
            return "pwm"
        if "复位" in rt or re.search(r"(RST|RESET)", r):
            return "reset"
        if "中断" in rt or "状态上报" in rt or "热插拔" in rt or "检测" in rt or "IRQ" in rt or re.search(r"\b(INT|HPD)\b", r):
            return "irq"
        if "模式" in rt or "通道选择" in rt or "MODE" in rt:
            return "mode"
        if "配置总线" in rt or "MDC" in rt or "MDIO" in rt or "I2C" in rt or re.search(r"\b(SCL|SDA)\b", r):
            return "config-bus"
        if "供电" in rt or "电源" in rt or "VBUS" in rt or "PWR" in rt or "使能" in rt or "ENABLE" in rt:
            return "power-enable"
        if "控制" in rt or "接口控制" in rt:
            return "ctrl-or-data"
        return "control"

    @staticmethod
    def _bsp_class_native(cls: str, category: str) -> bool:
        cat = (category or "").lower()
        if cls == "camera":
            return cat == "camera"
        if cls == "audio":
            return cat == "audio"
        if cls == "spi":
            return cat == "spi"
        if cls == "uart":
            return cat == "uart"
        if cls == "i2c":
            return True
        if cls == "dsi":
            return cat == "display"
        return True

    @staticmethod
    def _bsp_controller_of(pin_name: str) -> tuple[str | None, str | None]:
        n = (pin_name or "").upper().strip()
        if not n:
            return None, None
        m = re.match(r"^(UART\d+)_", n)
        if m:
            return m.group(1), "uart"
        m = re.match(r"^I2C(\d+)_", n)
        if m:
            return f"I2C{m.group(1)}", "i2c"
        m = re.match(r"^(SCL|SDA)(\d+)$", n)
        if m:
            return f"I2C{m.group(2)}", "i2c"
        m = re.match(r"^(SPI[A-Z]?\d+)_", n)
        if m:
            return m.group(1), "spi"
        if n.startswith("GBE_"):
            return "GMAC (以太网 MAC)", "gbe"
        if n.startswith("EDP") or n.startswith("DPAUX") or n.startswith("DP_"):
            return "eDP/DP TX", "display"
        if n.startswith("DSI") or n.startswith("MIPI"):
            return "MIPI DSI", "dsi"
        if n.startswith("USB"):
            return "USB", "usb"
        if n.startswith("DISP_PWM") or re.match(r"^PWM\d", n):
            return "DISP_PWM (背光)", "pwm"
        if re.match(r"^(I2S|PCM|TDM)", n):
            return "I2S/PCM (Audio)", "audio"
        if n.startswith("CMM"):
            return "CMM (Camera 控制)", "camera"
        if n.startswith("CONN_"):
            return "CONN (连接芯片控制)", "conn"
        if re.match(r"^GPIO[_\d]", n):
            return "GPIO (gpiolib)", "gpio"
        if n.startswith(("PWRKEY", "SYSRST", "HOMEKEY", "RESET")):
            return "按键/复位", "key"
        if n.startswith("MSDC"):
            return "MSDC (SD/eMMC)", "sd"
        return None, None

    @staticmethod
    def _bsp_pin_active_low(pin_name: str) -> bool:
        pn = (pin_name or "").upper().strip()
        if not pn:
            return False
        if pn.endswith("#") or pn.endswith("_N"):
            return True
        if pn.endswith("B") and len(pn) > 1:
            return True
        return False

    @staticmethod
    def _bsp_target_from_detail(detail: str) -> str:
        d = (detail or "").strip()
        if "→" not in d:
            return ""
        tail = d.split("→")[-1].strip()
        if not tail:
            return ""
        return tail

    @staticmethod
    def _bsp_is_serial_chip(chip: dict[str, Any]) -> bool:
        u = f"{chip.get('partName', '')} {chip.get('roleBadge', '')}".upper().replace(" ", "")
        return any(k in u for k in ("RS-232", "USB→UART", "USB转串口", "CP210", "CH340", "CH342", "CH343", "SP3243", "MAX3232", "MAX3243", "串口桥", "UART桥"))

    @staticmethod
    def _bsp_chip_driver_hint(chip: dict[str, Any]) -> str:
        rb = str(chip.get("roleBadge") or "")
        u = f"{chip.get('partName', '')} {rb} {chip.get('description', '')}".upper()
        if "FE8.1" in u or "FE2.1" in u or "集线器" in rb or "HUB" in rb:
            return "Linux 通用 usb-hub 驱动（无需专用驱动）；确认上行口枚举、供电与晶振（如有）"
        if "CP2102" in u or "CP210" in u:
            return "cp210x（drivers/usb/serial/cp210x.c）→ /dev/ttyUSB*；注意 RSTB 复位脚"
        if "CH343" in u or "CH342" in u or "CH340" in u:
            return "ch343（drivers/usb/serial/ch343.c，Linux 5.10+ 主线；旧内核需厂商驱动）"
        if "SP3243" in u or "MAX3232" in u or "MAX3243" in u or "RS-232" in rb:
            return "纯硬件 RS-232 收发器，无内核驱动；由对应 UART 控制器 + tty 驱动负责"
        if "RS0104" in u or "RS0204" in u or "TXS0104" in u or "电平转换" in rb:
            return "纯硬件电平转换，无驱动；确认两侧 IO 电压域与方向"
        if "ASW3742" in u or "MUX" in rb or "信号开关" in rb:
            return "高速模拟开关 / Mux：无内核驱动，由 GPIO(SEL) 选通；先固定电平再调高速链路"
        if "EJ899" in u or "6:4" in u or "TYPE-C" in rb or "PD" in rb:
            return "USB-C PD / Type-C Mux 控制器；走 Type-C/TCPM 或 I2C 配置"
        if "AN8801" in u or "以太网 PHY" in rb or "PHY" in rb:
            return "ethernet-phy 驱动（Generic PHY 或厂商驱动）+ MDIO 扫描；PHY 地址/模式由 strap 决定"
        if "变压器" in rb or "TRAN" in str(chip.get("partName", "")).upper():
            return "网络隔离变压器，无驱动"
        if "GS7632" in u or "GS7150" in u or "TPS55340" in u or "负载开关" in rb or "LDO" in rb or "升压" in rb:
            return "regulator：用 regulator-fixed / gpio-regulator 建模，驱动里 regulator_get/enable"
        if "GNSS" in rb or "LC79H" in u:
            return "GNSS 模块（串口/AT 或专用驱动）；确认供电、复位与 WAKEUP 时序"
        return "按器件型号匹配内核驱动或 i2c/spi 设备；确认供电、复位与配置总线后再 probe"

    def _bsp_collect_controls(self, trace: dict[str, Any]) -> list[dict[str, Any]]:
        controls: list[dict[str, Any]] = []
        index: dict[tuple[str, str], dict[str, Any]] = {}
        lane_by_id: dict[str, dict[str, Any]] = {}
        for ln in trace.get("lanes", []) + trace.get("upstreamLanes", []):
            if ln.get("id"):
                lane_by_id[ln["id"]] = ln
        conn_ref = (trace.get("connector") or {}).get("refdes", "")
        category = str(trace.get("category") or "").lower()

        def lane_target(ln: dict[str, Any]) -> str:
            if not ln:
                return ""
            if ln.get("connPinLabel"):
                cs = ln.get("connSignal") or ""
                return f"{conn_ref}.{ln.get('connPinLabel')}" + (f" ({cs})" if cs else "")
            if ln.get("targetBridgeRef"):
                return f"{ln.get('targetBridgeRef')}.{ln.get('bridgeLeftPin') or ''}".strip(".")
            return ""

        def add(gpio: Any, ball: Any, net: Any, role_text: str, detail: str, lane_id: str = "",
                shifter: Any = None, color: str = "", pin_name: str = "", chip_ref: str = "",
                via: Any = None) -> dict[str, Any] | None:
            g = str(gpio or "").strip()
            if not g:
                return None
            b = str(ball or "").strip()
            key = (g.upper(), b.upper())
            if key in index:
                c = index[key]
                if detail and detail not in c["detail"]:
                    c["detail"] = (c["detail"] + " ; " + detail).strip(" ;")
                if not c.get("laneId") and lane_id:
                    c["laneId"] = lane_id
                    c["laneTarget"] = lane_target(lane_by_id.get(lane_id, {}))
                if not c.get("shifter") and shifter:
                    c["shifter"] = shifter
                if not c.get("pinName") and pin_name:
                    c["pinName"] = pin_name
                if chip_ref and chip_ref not in c["refs"]:
                    c["refs"].append(chip_ref)
                return None
            cls = self._bsp_pin_class(g)
            rc = self._bsp_role_class(role_text, pin_name)
            if cls == "uart" and rc in ("ctrl-or-data", "control", "config-bus"):
                rc = "uart-data"
            elif cls == "i2c" and rc in ("ctrl-or-data", "control"):
                rc = "config-bus"
            elif rc == "ctrl-or-data":
                rc = "control"
            reuse = (cls in self._BSP_BUS_CLASSES and rc not in ("uart-data", "config-bus")
                     and not self._bsp_class_native(cls, category))
            c = {
                "gpio": g, "ball": b, "net": str(net or ""), "roleText": role_text or "",
                "detail": (detail or "").strip(), "laneId": lane_id or "", "shifter": shifter or None,
                "pinClass": cls, "role": rc, "reuse": reuse, "color": color or "",
                "pinName": pin_name or "", "chipRef": chip_ref or "", "via": via or [],
                "laneTarget": lane_target(lane_by_id.get(lane_id or "", {})),
                "refs": [chip_ref] if chip_ref else [],
            }
            index[key] = c
            controls.append(c)
            return c

        for g in trace.get("gpioSummary", []):
            ln = lane_by_id.get(g.get("laneId") or "", {})
            add(g.get("gpio"), g.get("ball"), g.get("net"), g.get("role", ""), g.get("detail", ""),
                g.get("laneId") or "", ln.get("shifter"), g.get("color") or "")

        for chip in trace.get("middleChips", []):
            cref = chip.get("refdes", "")
            for s in chip.get("supplies", []):
                eg = s.get("enGpio")
                if isinstance(eg, dict) and eg.get("gpio"):
                    reg = s.get("regulator") or {}
                    det = (f"控制 {reg.get('refdes', '')} 输出 {s.get('net', '')}" if reg.get("refdes")
                           else f"使能 {s.get('net', '')} 供电")
                    add(eg.get("gpio"), eg.get("ball"), eg.get("net"), "供电负载开关/LDO使能", det,
                        "", eg.get("shifter") or None, "green", "", cref)
            for p in chip.get("controlPins", []):
                if p.get("state") != "gpio" or not p.get("gpio"):
                    continue
                role_map = {"enable": "使能/电源控制", "reset": "硬件复位 (RST)", "mode": "模式/通道选择",
                            "irq": "中断/状态上报", "config": "配置总线"}
                rt = role_map.get(str(p.get("role") or ""), "控制")
                pn = str(p.get("pinName") or "")
                det = f"{cref}.{p.get('pin')} ({pn})"
                add(p.get("gpio"), p.get("ball"), p.get("net"), rt, det, "", p.get("shifter") or None,
                    "", pn, cref, p.get("via") or [])

        # Post-process: regulator hint, target, polarity
        for c in controls:
            det = c["detail"]
            c["activeLow"] = self._bsp_pin_active_low(c.get("pinName") or "")
            if not c.get("pinName") and "→" in det:
                tail = det.split("→")[-1].strip()
                m = re.search(r"\(([^()]+)\)\s*$", tail)
                if m:
                    c["pinName"] = m.group(1).strip()
                    c["activeLow"] = self._bsp_pin_active_low(c["pinName"])
            reg = None
            m = re.search(r"控制\s+([A-Z]+\d+[A-Z0-9]*)\s*(?:\(([^)]*)\))?\s*输出\s*(\S+)", det)
            if m:
                reg = {"refdes": m.group(1), "partName": m.group(2) or "", "outNet": m.group(3)}
            elif c["role"] == "power-enable" and c.get("laneId"):
                ln = lane_by_id.get(c["laneId"], {})
                rj = ln.get("regulator")
                if isinstance(rj, dict) and rj.get("refdes"):
                    reg = {"refdes": rj.get("refdes", ""), "partName": rj.get("partName", ""),
                           "outNet": rj.get("outNet", "") or c.get("net", "")}
            c["regulator"] = reg
            c["rail"] = (reg or {}).get("outNet", "")
            if c["role"] == "power-enable":
                c["role"] = "regulator-enable" if reg else "chip-enable"
            target = c.get("laneTarget") or ""
            if c["role"] == "regulator-enable" and reg:
                target = f"{reg.get('refdes', '')} → {c.get('rail', '')}"
            if not target:
                target = self._bsp_target_from_detail(det)
            c["target"] = target
        return controls

    @staticmethod
    def _bsp_ctrl_severity(c: dict[str, Any]) -> str:
        sev = SchematicAnalyzer._BSP_ROLE_SEVERITY.get(c.get("role", ""), "info")
        if c.get("reuse") and sev == "info":
            sev = "warning"
        return sev

    def _bsp_ctrl_attention(self, c: dict[str, Any]) -> dict[str, Any] | None:
        role = c.get("role", "")
        if role == "uart-data":
            return None
        sev = self._bsp_ctrl_severity(c)
        label = self._BSP_ROLE_LABELS.get(role, "控制")
        g, b = c["gpio"], c["ball"]
        ball_txt = f"({b})" if b else ""
        tgt = c.get("target") or c.get("net") or ""
        sh = c.get("shifter") or {}
        sh_txt = str(sh.get("label") or "")
        sh_mode = str(sh.get("mode") or "")
        sh_note = f"（{sh_txt}{' · ' + sh_mode if sh_mode else ''}）" if sh_txt else ""
        refs_txt = "/".join(c.get("refs") or [])
        via_pass = [str(v.get("refdes")) for v in (c.get("via") or []) if isinstance(v, dict) and v.get("refdes")]
        if role == "regulator-enable":
            rail = c.get("rail") or ""
            reg = c.get("regulator") or {}
            title = f"{g} {ball_txt} 受控供电使能 → {reg.get('refdes', '')} 输出 {rail}".strip()
            impact = f"未使能则 {rail or '后级供电'} 无输出，挂在该电源轨上的器件全部不工作/不枚举"
            action = (f"在 probe 之前把 {g}{ball_txt} 置{'低' if c['activeLow'] else '高'}有效电平"
                      f"（dts 用 regulator-fixed / gpio-regulator 建模）{sh_note}，再释放后级复位；量测 {rail or '输出'} 电压确认")
        elif role == "chip-enable":
            who = f"{refs_txt} " if refs_txt else ""
            title = f"{g} {ball_txt} → {tgt} {label}".strip()
            impact = f"{who}未使能时对应通道不工作/无输出（芯片处于关断或高阻）"
            extras = []
            pin_nm = str(c.get("pinName") or "")
            pin_up = pin_nm.upper()
            is_shut_pin = any(k in pin_up for k in ("OFF", "SHDN", "SHUT", "STBY", "PDN"))
            if pin_nm:
                if is_shut_pin and c["activeLow"]:
                    extras.append(f"引脚 {pin_nm} 带 # 后缀（低=关断/强制关断，正常工作要求拉高）")
                else:
                    extras.append(f"引脚 {pin_nm} {'低有效（低=断言该功能）' if c['activeLow'] else '高有效'}")
            if sh_txt:
                extras.append(f"经 {sh_txt}{'（' + sh_mode + '）' if sh_mode else ''}")
            action = f"按芯片手册把 {g}{ball_txt} 置为工作电平后再访问器件" + ("：" + "；".join(extras) if extras else "")
            if is_shut_pin:
                action += "；先把该脚拉高让芯片退出关断/待机，再验证输出"
        elif role == "reset":
            who = f"{refs_txt} " if refs_txt else ""
            title = f"{g} {ball_txt} → {tgt} {label}".strip()
            impact = f"{who}复位未释放（或极性搞反）时不应答：总线枚举/寄存器读取失败"
            action = (f"先把 {g}{ball_txt} 置复位有效、延时后再释放{sh_note}；按 MOSFET 级数确认最终极性，"
                      f"复位释放后读芯片 ID 验证")
        elif role == "mode":
            title = f"{g} {ball_txt} → {tgt} {label}".strip()
            impact = "模式/通道选择电平不对时信号走错支路，设备完全不通（或选到未贴片通道）"
            action = (f"加载驱动/发起探测前先设置 {g}{ball_txt} 到目标通道电平并保持{sh_note}；"
                      f"可用 gpio-mux 或 early GPIO 固定电平")
        elif role == "irq":
            title = f"{g} {ball_txt} → {tgt} {label}".strip()
            impact = "未配置中断/触发沿或上拉不对时，热插拔与状态事件无响应"
            action = (f"将 {g}{ball_txt} 配为输入并声明中断（触发沿按芯片手册），必要时启用上拉{sh_note}；"
                      f"用 /proc/interrupts 验证计数")
        elif role == "backlight-enable":
            title = f"{g} {ball_txt} → {tgt} 背光使能".strip()
            impact = "不使能则背光不亮（有图像但黑屏），或上电时序不对导致闪屏"
            action = f"在 panel/背光驱动初始化时把 {g}{ball_txt} 置有效使能{sh_note}"
        elif role == "pwm":
            title = f"{g} {ball_txt} → 背光 PWM 调光".strip()
            impact = "PWM 通道/极性配错会导致亮度不可调、闪烁或反相（最亮/最暗颠倒）"
            action = f"dts 配 pwm-backlight：pwms 指向 {g}，设置 default-brightness 并确认极性{sh_note}"
        elif role == "config-bus":
            title = f"{g} {ball_txt} → {tgt} {label}".strip()
            impact = "配置总线被占用或时序/频率不对，器件无法识别、寄存器读写失败"
            action = f"确认 {g}{ball_txt} 所属控制器的 dts 节点与频率，扫描地址/PHY ID 验证"
        else:
            title = f"{g} {ball_txt} → {tgt} {label}".strip()
            impact = "接口控制/状态脚，需结合芯片手册确认方向与有效电平"
            action = f"确认 {g}{ball_txt} 的方向（输入/输出）与有效电平，按功能在 dts/驱动中配置"
        if via_pass:
            action += f"；串联器件 {'/'.join(via_pass)} 贴装需确认"
        if c.get("reuse"):
            title = "功能脚复用 · " + title
            action += f"；注意 {g} 是功能复用脚（原功能非 GPIO），需在 pinctrl 中切为 GPIO 或确认原控制器未占用"
        tags = ["PIN 脚", label]
        if c.get("reuse"):
            tags.append("功能脚复用为 GPIO")
        if c.get("activeLow"):
            tags.append("低有效")
        if sh_txt:
            tags.append("经 MOSFET/电平转换")
        return {
            "severity": sev, "kind": "reuse" if c.get("reuse") else ("power" if role == "regulator-enable" else "pin"),
            "title": title, "target": f"{g} · {b} · {c.get('net', '')}".strip(" ·"),
            "tags": tags, "impact": impact, "action": action,
            "lanes": [c["laneId"]] if c.get("laneId") else [], "refs": list(c.get("refs") or []),
        }

    def _build_bsp_review(self, trace: dict[str, Any]) -> dict[str, Any]:
        soc = trace.get("soc") or {}
        conn = trace.get("connector") or {}
        chips = trace.get("middleChips", []) or []
        category = str(trace.get("category") or "").lower()
        controls = self._bsp_collect_controls(trace)
        lane_by_id = {ln.get("id"): ln for ln in (trace.get("lanes", []) + trace.get("upstreamLanes", [])) if ln.get("id")}

        # Direct connector/bridge control lanes wired straight into a repurposed SoC bus pin
        lane_reuse: list[dict[str, Any]] = []
        lane_reuse_pins: set[str] = set()
        ctrl_names_seen = {c["gpio"].upper() for c in controls}
        for ln in trace.get("lanes", []) + trace.get("upstreamLanes", []):
            if ln.get("category") != "ctrl":
                continue
            sp = ln.get("socPin")
            if not isinstance(sp, dict) or not sp.get("pinName"):
                continue
            pn = str(sp["pinName"]).upper()
            if pn in ctrl_names_seen or ln.get("gpioPill"):
                continue
            cls = self._bsp_pin_class(pn)
            if cls == "gpio":
                continue
            sig_text = f"{ln.get('netRight', '')} {ln.get('bridgeLeftPin', '')} {ln.get('connSignal', '')}".upper()
            bus_reuse = cls in self._BSP_BUS_CLASSES and not self._bsp_class_native(cls, category)
            ctrl_reuse = bool(re.search(r"(RST|RESET|PDN|SHDN|SHUT|STBY|SEL|MODE)", sig_text)) and not bool(
                re.search(r"(RST|RESET|PDN|SHDN|SHUT|STBY|SEL|MODE)", pn))
            if not (bus_reuse or ctrl_reuse):
                continue
            if ln.get("connPinLabel"):
                where = f"{conn.get('refdes', '')}.{ln.get('connPinLabel')} ({ln.get('connSignal', '')})"
                sig_label = str(ln.get("connSignal") or ln.get("connPinLabel") or "")
            else:
                where = f"{ln.get('targetBridgeRef', '')}.{ln.get('bridgeLeftPin', '')}"
                m_pin = re.search(r"\(([^()]+)\)", str(ln.get("bridgeLeftPin") or ""))
                sig_label = m_pin.group(1) if m_pin else str(ln.get("netRight") or "")
            lane_reuse_pins.add(pn)
            lane_reuse.append({
                "severity": "warning", "kind": "reuse",
                "title": f"功能脚复用 · {where} 直连 SoC {sp['pinName']} ({sp.get('ball', '')})",
                "target": f"{sp['pinName']} · {sp.get('ball', '')}", "tags": ["PIN 脚", "功能脚复用", "SoC 功能脚"],
                "impact": f"SoC 的 {sp['pinName']} 属于 {cls} 功能脚，却直接用作 {sig_label} 控制/状态信号；按原控制器功能配置会导致该脚被占用、信号不通",
                "action": f"在 pinctrl 中把 {sp.get('ball', '')} 配为 GPIO（方向按信号定义），确认原 {cls} 控制器未占用该脚；通过 {ln.get('netRight', '')} 量测/读电平验证",
                "lanes": [ln.get("id", "")] if ln.get("id") else [], "refs": [sp.get("ball", "")] if sp.get("ball") else [],
            })

        # ---- SoC pins & controller groups (driver-stack perspective) ----
        soc_pins: dict[str, dict[str, Any]] = {}

        def add_soc_pin(pin_name: Any, ball: Any, net: Any) -> None:
            pn = str(pin_name or "").strip()
            b = str(ball or "").strip()
            if not pn:
                return
            k = b or pn
            if k not in soc_pins:
                soc_pins[k] = {"pinName": pn, "ball": b, "net": str(net or "")}

        for ln in trace.get("lanes", []) + trace.get("upstreamLanes", []):
            sp = ln.get("socPin")
            if isinstance(sp, dict) and sp.get("pinName"):
                add_soc_pin(sp.get("pinName"), sp.get("ball"), sp.get("net"))
            gp = ln.get("gpioPill")
            if isinstance(gp, dict) and gp.get("gpio"):
                add_soc_pin(gp.get("gpio"), gp.get("ball"), gp.get("net"))
        for g in trace.get("gpioSummary", []):
            add_soc_pin(g.get("gpio"), g.get("ball"), g.get("net"))

        gpio_driven = {c["gpio"].upper() for c in controls if c["role"] not in ("uart-data", "config-bus", "pwm")} | lane_reuse_pins
        ctrl_groups: dict[str, dict[str, Any]] = {}
        for sp in soc_pins.values():
            if sp["pinName"].upper() in gpio_driven:
                cname, kind = "GPIO (gpiolib)", "gpio"
            else:
                cname, kind = self._bsp_controller_of(sp["pinName"])
            if not cname:
                continue
            grp = ctrl_groups.setdefault(cname, {"name": cname, "kind": kind, "pins": [], "balls": []})
            if sp["pinName"] not in grp["pins"]:
                grp["pins"].append(sp["pinName"])
            if sp["ball"] and sp["ball"] not in grp["balls"]:
                grp["balls"].append(sp["ball"])

        ctrl_order = {"display": 1, "dsi": 2, "usb": 3, "gbe": 4, "uart": 5, "i2c": 6, "spi": 7,
                      "camera": 8, "audio": 9, "pwm": 10, "gpio": 11, "key": 12, "conn": 13, "sd": 14}
        sorted_ctrls = sorted(ctrl_groups.values(), key=lambda x: (ctrl_order.get(x["kind"], 50), x["name"]))
        soc_label = f"{soc.get('refdes', 'SoC')} · {soc.get('partName', 'SoC')}"

        driver_stack: list[dict[str, Any]] = []
        for grp in sorted_ctrls:
            driver_stack.append({
                "layer": "SoC 控制器", "kind": grp["kind"], "name": grp["name"], "chip": soc_label,
                "pins": grp["pins"][:10], "balls": grp["balls"][:10],
                "driver": self._BSP_DRIVER_HINTS.get(grp["kind"], "确认控制器节点与 pinctrl"),
                "badge": "",
            })
        for ch in chips:
            driver_stack.append({
                "layer": "转换/桥接芯片", "kind": "chip", "name": f"{ch.get('refdes', '')} · {ch.get('partName', '')}",
                "chip": ch.get("refdes", ""), "badge": ch.get("roleBadge", ""),
                "pins": [str(p.get("pinName") or "") for p in ch.get("relatedPins", [])][:8], "balls": [],
                "driver": self._bsp_chip_driver_hint(ch), "bspCritical": bool(ch.get("bspCritical")),
            })

        # ---- relations (control links from the driver's perspective) ----
        relations: list[dict[str, Any]] = []
        for c in controls:
            role = c["role"]
            sh = c.get("shifter") or {}
            parts = []
            if sh.get("label"):
                parts.append(str(sh["label"]) + (f"（{sh['mode']}）" if sh.get("mode") else ""))
            vias = [str(v.get("refdes")) for v in (c.get("via") or []) if isinstance(v, dict) and v.get("refdes")]
            if vias:
                parts.append("串联 " + "/".join(vias))
            via_txt = " + ".join(parts) if parts else "直连"
            relations.append({
                "gpio": c["gpio"], "ball": c["ball"], "net": c["net"],
                "from": f"{c['gpio']} (Ball {c['ball']})" if c["ball"] else c["gpio"],
                "via": via_txt, "to": c.get("target") or c["net"], "role": role,
                "roleLabel": self._BSP_ROLE_LABELS.get(role, "控制"),
                "meaning": self._BSP_ROLE_MEANINGS.get(role, ""),
                "reuse": bool(c.get("reuse")), "activeLow": bool(c.get("activeLow")),
                "severity": self._bsp_ctrl_severity(c), "laneId": c.get("laneId") or "",
                "chipRefs": list(c.get("refs") or []),
            })
        relations.sort(key=lambda r: ({"critical": 0, "warning": 1, "info": 2}.get(r["severity"], 3), 0 if r["role"] != "uart-data" else 1))

        # ---- attention items ----
        attention: list[dict[str, Any]] = []
        for c in controls:
            it = self._bsp_ctrl_attention(c)
            if it:
                attention.append(it)

        # ERC findings grouped
        erc_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for e in trace.get("ercIssues", []) or []:
            code = str(e.get("code") or "")
            key = (code or str(e.get("title") or ""), str(e.get("severity") or "warning"))
            erc_groups.setdefault(key, []).append(e)
        for (code, sev0), items in erc_groups.items():
            n = len(items)
            e0 = items[0]
            if code == "connector.nonstandard_hv":
                attention.append({
                    "severity": "critical", "kind": "reuse", "title": str(e0.get("title") or "非标高压复用风险"),
                    "target": str(e0.get("targetRef") or ""), "tags": ["ERC", "接口复用", "烧毁风险"],
                    "impact": str(e0.get("detail") or ""),
                    "action": "整机只配专用线材/屏线并在结构上防呆；BSP 无法用软件规避，bring-up 前务必确认，严禁盲插通用线缆",
                    "lanes": [], "refs": [str(e0.get("targetRef") or "")] if e0.get("targetRef") else [],
                })
            elif code == "diff.polarity_swap":
                first_titles = "；".join(str(i.get("title") or "") for i in items[:2])
                refs_in = []
                for i in items:
                    tr0 = str(i.get("targetRef") or "")
                    if tr0 and tr0 not in refs_in:
                        refs_in.append(tr0)
                pair = re.search(r"([A-Za-z]+\d+)\.\S+\s*\([PN]\)\s*↔\s*([A-Za-z]+\d+)\.", str(e0.get("title") or ""))
                pair_txt = f"{pair.group(1)} ↔ {pair.group(2)}" if pair else "差分对"
                attention.append({
                    "severity": "warning", "kind": "erc",
                    "title": f"差分极性交叉/反接 ×{n}（{pair_txt}）",
                    "target": "、".join(dict.fromkeys(refs_in[:4])) or pair_txt, "tags": ["ERC", "差分极性"],
                    "impact": f"{first_titles}。P/N 交叉若 PHY 不支持自动极性纠正（Auto MDI-X / polarity swap）会导致链路不通或误码",
                    "action": "查 PHY 手册确认是否默认开启自动极性纠正；否则改原理图交叉或由驱动写 PHY 寄存器做 polarity swap，并在 bring-up 时用 ethtool/眼图确认链路质量",
                    "lanes": [], "refs": refs_in[:4],
                })
            elif code == "symbol.pin_semantic_mismatch":
                attention.append({
                    "severity": "warning" if sev0 != "error" else "critical", "kind": "erc",
                    "title": str(e0.get("title") or "符号引脚语义错位") + (f" ×{n}" if n > 1 else ""),
                    "target": "", "tags": ["ERC", "符号错位"],
                    "impact": str(e0.get("detail") or ""),
                    "action": "原理图符号复用导致引脚名与真实功能不一致：以网络实际连接为准，驱动按真实功能（LDO 使能/控制）配置，勿被符号名误导",
                    "lanes": [], "refs": [],
                })
            else:
                att_sev = {"error": "critical", "warning": "warning", "info": "info"}.get(sev0, "warning")
                attention.append({
                    "severity": att_sev, "kind": "erc",
                    "title": str(e0.get("title") or code) + (f" ×{n}" if n > 1 else ""),
                    "target": "", "tags": ["ERC"], "impact": str(e0.get("detail") or ""),
                    "action": "按 ERC 提示核查硬件连接；软件侧确认对应网络/引脚是否影响驱动探测",
                    "lanes": [], "refs": [],
                })

        # Direct SoC-function-pin reuse on control lanes
        attention.extend(lane_reuse)

        # Serial bridge / console reuse & multi-bridge conflicts
        serial_like = [ch for ch in chips if self._bsp_is_serial_chip(ch)]
        usb_serial = [ch for ch in serial_like if "RS-232" not in f"{ch.get('partName', '')} {ch.get('roleBadge', '')}".upper()]
        if serial_like and category not in ("uart",):
            refs = [ch.get("refdes", "") for ch in serial_like]
            chips_txt = "、".join(f"{ch.get('refdes', '')} {ch.get('partName', '')}" for ch in serial_like[:3])
            pin_hits, lane_hits = [], []
            for ln in trace.get("lanes", []):
                if ln.get("bridgeRef") in refs:
                    pin_hits.append(f"{ln.get('connPinLabel', '')} {ln.get('connSignal', '')}".strip())
                    if ln.get("id"):
                        lane_hits.append(ln["id"])
            pins_txt = "、".join(dict.fromkeys(pin_hits[:4]))
            attention.append({
                "severity": "critical" if category in ("display", "usb") else "warning", "kind": "reuse",
                "title": f"接口复用为串口通道：{chips_txt}",
                "target": pins_txt, "tags": ["功能复用", "串口/调试口"],
                "impact": f"{trace.get('subtitle', '')} 本非串口接口，但 {pins_txt or '部分引脚'} 经 {chips_txt} 接到 SoC UART；外接显示器/设备会与调试串口冲突，甚至互相损坏",
                "action": "确认复用是产品设计（如工控调试口）；BSP 只使能需要的 UART 节点，避免把该串口 console 与显示/USB 同时启用；调试时勿热插拔外设",
                "lanes": lane_hits[:3], "refs": refs,
            })
        if len(usb_serial) >= 2:
            refs = [ch.get("refdes", "") for ch in usb_serial]
            names = "、".join(f"{ch.get('refdes', '')} {ch.get('partName', '')}" for ch in usb_serial[:4])
            attention.append({
                "severity": "warning", "kind": "conflict",
                "title": f"同一接口并联 {len(usb_serial)} 颗 USB 转串口桥片：{names}",
                "target": "、".join(refs), "tags": ["二选一/兼容贴片", "桥片"],
                "impact": "同一条 UART/USB 通道挂多颗桥片（兼容贴片/BOM 二选一）：实际只贴一颗时另一颗不枚举；若都贴上会出现两个 ttyUSB 争用同一 UART",
                "action": "核对 BOM/贴片与 0Ω 跳线电阻；驱动同时编入 ch343 与 cp210x（或按实际裁剪），用 lsusb -t / ls /dev/ttyUSB* 确认只出现预期设备",
                "lanes": [], "refs": refs,
            })

        # Fixed strap / mode pins
        strap_lines: list[str] = []
        strap_refs: list[str] = []
        for ch in chips:
            for p in ch.get("controlPins", []):
                if p.get("state") in ("fixed_high", "fixed_low") and p.get("role") == "mode":
                    lvl = "高" if p.get("state") == "fixed_high" else "低"
                    strap_lines.append(f"{ch.get('refdes', '')}.{p.get('pinName', '')}={lvl}（{p.get('note', '') or '固定电平'}）")
                    if ch.get("refdes") not in strap_refs:
                        strap_refs.append(ch.get("refdes", ""))
        if strap_lines:
            attention.append({
                "severity": "info", "kind": "strap",
                "title": f"strap/固定电平配置脚 {len(strap_lines)} 个：{'；'.join(strap_lines[:3])}" + ("…" if len(strap_lines) > 3 else ""),
                "target": "、".join(strap_refs), "tags": ["固定电平", "Strap"],
                "impact": "上电复位时被采样，决定 PHY 地址/工作模式或通道默认态；驱动无法用软件改写（除非可改上下拉）",
                "action": "按实际上下拉配置驱动（如 PHY 地址、MDIO 扫描范围、默认通道）；不要把这些脚当 GPIO 输出翻转",
                "lanes": [], "refs": strap_refs,
            })

        # Unresolved input-like control pins (noise filtered)
        unresolved: list[str] = []
        for ch in chips:
            for p in ch.get("controlPins", []):
                if p.get("state") != "unresolved":
                    continue
                pn = str(p.get("pinName") or "").upper()
                if any(k in pn for k in ("SUSPEND", "HPD", "ACT", "CEC", "SPI", "CS")):
                    continue
                if re.search(r"(RST|RESET|ENABLE|^EN|MODE|SEL|OE|STBY|PDN|SHDN|FORCE)", pn):
                    unresolved.append(f"{ch.get('refdes', '')}.{p.get('pinName', '')}（{p.get('net', '') or 'NC'}）")
        if unresolved:
            attention.append({
                "severity": "warning", "kind": "pin",
                "title": f"未解析的控制脚 {len(unresolved)} 个：{'、'.join(unresolved[:4])}",
                "target": "", "tags": ["未解析", "需硬件确认"],
                "impact": "这些控制脚既未追到 SoC GPIO，也不是明确的固定电平（可能悬空/外部电路/NC）；若实际需要控制则驱动会缺配置",
                "action": "查原理图确认是 NC 还是外接电路；若需控制则补 GPIO 并在驱动中处理，否则确保默认上下拉使芯片处于期望状态",
                "lanes": [], "refs": [],
            })

        # Debug UART console presence
        for grp in ctrl_groups.values():
            if grp["name"] == "UART0":
                attention.append({
                    "severity": "info", "kind": "function",
                    "title": f"调试串口 UART0：{'、'.join(grp['pins'][:4])}",
                    "target": "、".join(grp["balls"][:4]), "tags": ["Console", "调试串口"],
                    "impact": "通常作为启动 console/登录串口（经电平转换到 DEBUG 排针），内核日志与 getty 会占用",
                    "action": "确认内核 console 参数与 getty 配置；应用层不要重复打开；如需复用为普通串口先关闭 console",
                    "lanes": [], "refs": [],
                })

        # Sort attention (critical > warning > info, stable within group), assign ids
        sev_rank = {"critical": 0, "warning": 1, "info": 2}
        attention.sort(key=lambda a: sev_rank.get(a.get("severity"), 3))
        for i, a in enumerate(attention, 1):
            a["id"] = f"att_{i}"
            a.setdefault("lanes", [])
            a.setdefault("refs", [])
            a.setdefault("target", "")

        # ---- Bring-up steps ----
        steps: list[dict[str, Any]] = []

        def add_step(phase: str, title: str, detail: str, verify: str, lane: str = "",
                     pins: Any = None, severity: str = "normal") -> None:
            steps.append({
                "order": len(steps) + 1, "phase": phase,
                "phaseLabel": self._BSP_PHASE_LABELS.get(phase, phase),
                "title": title, "detail": detail, "verify": verify,
                "laneId": lane or "", "pins": list(pins or []), "severity": severity,
            })

        def gb(c: dict[str, Any]) -> str:
            return f"{c['gpio']}({c['ball']})" if c.get("ball") else c["gpio"]

        # 1) power
        reg_enables = [c for c in controls if c["role"] == "regulator-enable"]
        for c in reg_enables:
            reg = c.get("regulator") or {}
            rail = c.get("rail") or ""
            sh = c.get("shifter") or {}
            affected = sorted({f"{ch.get('refdes', '')}" for ch in chips
                               for s in ch.get("supplies", []) if s.get("net") == rail})
            aff_txt = f"；该轨还给 {'、'.join(affected)} 供电" if affected else ""
            add_step("power",
                     f"拉{'低' if c['activeLow'] else '高'} {gb(c)} → {reg.get('refdes', '')} 输出 {rail}",
                     f"{c['gpio']} 控制 {reg.get('refdes', '')} ({reg.get('partName', '')}) 输出 {rail}{aff_txt}；"
                     f"用 regulator-fixed/gpio-regulator 建模，probe 前先使能"
                     + (f"，经 {sh.get('label')}（{sh.get('mode', '')}）" if sh.get("label") else ""),
                     f"万用表量测 {rail} 电压正常后再访问后级器件 / 释放后级复位",
                     c.get("laneId") or "", [f"{c['gpio']} · {c['ball']}"], "critical")
        if not reg_enables:
            rails: list[str] = []
            for ln in trace.get("lanes", []):
                n = str(ln.get("netRight") or "")
                if ln.get("category") == "power" and n and n not in rails and not n.startswith("GND"):
                    rails.append(n)
            for ch in chips:
                for s in ch.get("supplies", []):
                    n = str(s.get("net") or "")
                    if n and not re.match(r"^N\d{5,}$", n) and n not in rails and not n.startswith("+"):
                        rails.append(n)
            if rails:
                add_step("power", f"确认供电轨就绪：{'、'.join(rails[:5])}",
                         f"未发现受 GPIO 控制的供电使能，本接口供电来自板级常开电源/PMIC；共涉及 {len(rails)} 路电源",
                         f"上电后先量测 {'、'.join(rails[:3])} 电压是否正常", "", rails[:5])

        # 2) clock / reset
        resets = [c for c in controls if c["role"] == "reset"]
        crystals = [(ch.get("refdes", ""), ch.get("crystal")) for ch in chips if ch.get("crystal")]
        for c in resets:
            sh = c.get("shifter") or {}
            add_step("clock", f"释放复位：{gb(c)} → {c.get('target') or c['net']}",
                     f"先置复位有效、延时后释放"
                     + (f"；经 {sh.get('label')}（{sh.get('mode', '')}），注意实际极性" if sh.get("label") else "")
                     + f"；目标 {c.get('target') or c['net']}",
                     "复位释放后读取芯片 ID/寄存器或观察总线枚举成功",
                     c.get("laneId") or "", [f"{c['gpio']} · {c['ball']}"], "critical")
        if crystals:
            add_step("clock", "确认桥片时钟：" + "、".join(f"{r} {x}" for r, x in crystals),
                     "桥片/PHY 依赖外部晶振或时钟输入，无时钟时总线无响应",
                     "示波器量测晶振/时钟脚起振，或读芯片状态寄存器", "", [str(x) for _, x in crystals])

        # 3) enable / mode
        en_mode = [c for c in controls if c["role"] in ("chip-enable", "mode", "backlight-enable")]
        if en_mode:
            names = "、".join(gb(c) for c in en_mode[:6])
            lines = []
            for c in en_mode:
                sh = c.get("shifter") or {}
                pin_txt = ""
                if c.get("pinName"):
                    pin_txt = f"，引脚 {c['pinName']} {'低有效' if c['activeLow'] else '高有效'}"
                if c["role"] == "mode":
                    lvl_txt = "置目标通道电平"
                elif c["role"] == "chip-enable":
                    lvl_txt = "按手册置工作电平" + pin_txt
                else:
                    lvl_txt = "置有效使能"
                lines.append(f"{gb(c)} → {c.get('target') or c['net']}（{self._BSP_ROLE_LABELS.get(c['role'], '')}，{lvl_txt}"
                             + (f"，经 {sh.get('label')}" if sh.get("label") else "") + "）")
            add_step("enable", f"配置使能/模式脚：{names}", "；".join(lines[:6]),
                     "按目标通道/功能置位后确认桥片使能或链路选通（必要时万用表量测对应引脚电平）",
                     en_mode[0].get("laneId") or "", [f"{c['gpio']} · {c['ball']}" for c in en_mode[:6]],
                     "critical" if any(c["role"] in ("chip-enable", "backlight-enable") for c in en_mode) else "normal")

        # 4) pinmux
        reused = [c for c in controls if c.get("reuse")]
        ctrl_names = [g["name"] for g in sorted_ctrls if g["kind"] != "gpio"]
        pm_parts = []
        if ctrl_names:
            pm_parts.append("控制器功能脚：" + "、".join(ctrl_names[:6]))
        if reused:
            pm_parts.append("功能复用为 GPIO 控制：" + "、".join(
                f"{c['gpio']}({c['ball']})→{self._BSP_ROLE_LABELS.get(c['role'], '')}" for c in reused[:6]))
        if pm_parts:
            add_step("pinmux", "配置 pinctrl 引脚复用", "；".join(pm_parts) +
                     "；在 dts pinctrl 节点把每个 ball 切到目标功能（GPIO 输出或控制器功能）",
                     "读 /sys/kernel/debug/pinctrl/*/pinmux-pins 确认 ball 复用值符合预期",
                     "", [f"{c['gpio']} · {c['ball']}" for c in reused[:6]])

        # 5) controller drivers
        ctrl_entries = [d for d in driver_stack if d["layer"] == "SoC 控制器" and d["kind"] != "gpio"]
        if ctrl_entries:
            names = "、".join(d["name"] for d in ctrl_entries[:6])
            detail = "；".join(f"{d['name']}（{', '.join(d['balls'][:3]) or '—'}）→ {d['driver']}" for d in ctrl_entries[:4])
            verify_map = {
                "display": "cat /sys/class/drm/card*/status = connected，dmesg 无 AUX/HPD 超时",
                "dsi": "DRM 识别到 DSI panel，画面正常",
                "usb": "lsusb / lsusb -t 枚举正常，dmesg 无枚举失败",
                "gbe": "ip link 为 UP，ethtool 显示 link up 与速率",
                "uart": "ls /dev/ttyS* 存在，环回收发正常",
                "i2c": "i2cdetect -l 列出控制器，可扫描到器件地址",
                "spi": "spi 设备探测成功（/dev/spidev* 或 dmesg）",
                "pwm": "/sys/class/pwm 通道可导出并调占空比",
                "camera": "media-ctl/v4l2 设备节点出现，抓流正常",
                "audio": "aplay -l 看到声卡，播放在 DAPM 路由下正常",
                "gpio": "gpioinfo / /sys/class/gpio 可申请并控制",
                "key": "evtest 捕获按键事件",
                "conn": "连接芯片固件加载成功、电源/复位时序正常",
                "sd": "/dev/mmcblk* 识别到卡",
            }
            vlines = [verify_map[d["kind"]] for d in ctrl_entries[:3] if d["kind"] in verify_map]
            add_step("controller", f"使能 SoC 控制器：{names}", detail,
                     "；".join(vlines) or "确认控制器 probe 成功、设备节点出现", "", [d["name"] for d in ctrl_entries[:6]])

        # 6) bridge / PHY chips
        if chips:
            names = "、".join(f"{ch.get('refdes', '')} {ch.get('partName', '')}" for ch in chips[:5])
            detail = "；".join(f"{ch.get('refdes', '')} {ch.get('partName', '')}（{ch.get('roleBadge', '')}）：{self._bsp_chip_driver_hint(ch)}"
                              for ch in chips[:5])
            chip_hints = [self._bsp_chip_driver_hint(ch).lower() for ch in chips]
            vparts = []
            if any("usb-hub" in h or "cp210" in h or "ch343" in h for h in chip_hints):
                vparts.append("lsusb -t 查看 Hub/桥片枚举层级与下游设备")
            if any("ethernet-phy" in h or "mdio" in h for h in chip_hints):
                vparts.append("dmesg 确认 PHY ID 与 link up，ethtool 查看协商速率")
            if any("regulator" in h for h in chip_hints):
                vparts.append("regulator_summary 查看使能计数与输出电压")
            vparts.append("dmesg | grep -iE 'probe|ttyUSB|hub|phy' 无 -ENODEV / -EPROBE_DEFER")
            add_step("bridge", f"驱动/枚举桥片与 PHY：{names}", detail, "；".join(vparts),
                     "", [ch.get("refdes", "") for ch in chips[:6]],
                     "critical" if any(ch.get("bspCritical") for ch in chips) else "normal")

        # 7) irq / hotplug
        irqs = [c for c in controls if c["role"] == "irq"]
        if irqs:
            names = "、".join(gb(c) for c in irqs[:6])
            detail = "；".join(f"{gb(c)} → {c.get('target') or c['net']}" for c in irqs[:6])
            add_step("irq", f"配置中断/热插拔脚：{names}", detail + "；配为输入并按芯片手册设置触发沿/上拉",
                     "cat /proc/interrupts 确认中断计数随插拔/事件递增",
                     irqs[0].get("laneId") or "", [f"{c['gpio']} · {c['ball']}" for c in irqs[:6]])

        # 8) verify
        kinds = {d["kind"] for d in driver_stack}
        vlines2 = []
        if "display" in kinds or "dsi" in kinds:
            vlines2.append("显示：/sys/class/drm/card*/status = connected，能读 EDID 且画面稳定无闪屏")
        if "usb" in kinds:
            vlines2.append("USB：lsusb -t 层级正确，热插拔可识别")
        if "gbe" in kinds:
            vlines2.append("以太网：ip link 为 UP，ethtool 显示协商速率，ping 通")
        if "uart" in kinds or any(c["role"] == "uart-data" for c in controls):
            vlines2.append("串口：短接 TX/RX 环回收发正常，或接 PC 终端收发无误码")
        if any(c["role"] in ("pwm", "backlight-enable") for c in controls):
            vlines2.append("背光：/sys/class/backlight 调亮度生效，PWM 占空比随亮度变化")
        if not vlines2:
            vlines2.append("按接口功能触发并量测对应控制脚电平变化，确认驱动 probe 与用户态设备节点出现")
        add_step("verify", "功能环回与验收", "；".join(vlines2),
                 "dmesg 无报错、设备节点与用户态功能正常")

        # ---- checklist (compact self-check derived from step verifies) ----
        checklist = [{"order": s["order"], "phase": s["phaseLabel"], "text": s["verify"], "severity": s["severity"]} for s in steps]
        for a in attention:
            if a["severity"] == "critical" and len(checklist) < 14:
                checklist.append({"order": len(checklist) + 1, "phase": "关键项", "text": a["action"], "severity": "critical"})

        counts = {sv: sum(1 for a in attention if a["severity"] == sv) for sv in ("critical", "warning", "info")}
        ctrl_names_all = [g["name"] for g in sorted_ctrls if g["kind"] != "gpio"]
        chip_names = [f"{ch.get('refdes', '')} {ch.get('partName', '')}" for ch in chips]
        reuse_cnt = sum(1 for c in controls if c.get("reuse")) + len(lane_reuse_pins)
        ctrl_cnt = sum(1 for c in controls if c["role"] != "uart-data")
        if not controls and not chips:
            summary = (f"从 BSP 驱动调试视角：{trace.get('title', '')} 为电源/直连类接口，未发现 SoC 控制脚与转换芯片；"
                       f"BSP 侧无需额外 GPIO 配置，按供电/上电时序确认即可。")
        else:
            chips_clause = (f"经 {len(chip_names)} 颗转换/桥接芯片（{'、'.join(chip_names[:3])}{' 等' if len(chip_names) > 3 else ''}）到 {conn.get('refdes', '接口')}"
                            if chip_names else f"直接连到 {conn.get('refdes', '接口')}（无中间转换芯片）")
            summary = (
                f"从 BSP 驱动调试视角：{soc_label} 侧涉及 {'、'.join(ctrl_names_all[:4]) or 'GPIO 控制'}，"
                f"{chips_clause}；"
                f"共识别 {ctrl_cnt} 个控制脚" + (f"，其中 {reuse_cnt} 个是功能脚复用为 GPIO" if reuse_cnt else "") +
                f"。先处理 {counts['critical']} 项关键项，再关注 {counts['warning']} 项注意项，按下方 bring-up 顺序逐项验证。"
            )
        headline = (f"{counts['critical']} 关键 · {counts['warning']} 注意 · {counts['info']} 提示")
        return {
            "agent": dict(self._BSP_AGENT),
            "interfaceId": trace.get("interfaceId", ""),
            "title": trace.get("title", ""),
            "headline": headline,
            "summary": summary,
            "stats": {
                "critical": counts["critical"], "warning": counts["warning"], "info": counts["info"],
                "gpio": ctrl_cnt, "reused": reuse_cnt, "chips": len(chips),
                "controllers": len(sorted_ctrls), "steps": len(steps), "relations": len(relations),
            },
            "attention": attention,
            "relations": relations,
            "driverStack": driver_stack,
            "bringup": steps,
            "checklist": checklist,
        }

    def _check_erc_and_domain_rules(
        self,
        iface_meta: dict[str, Any],
        involved_refs: set[str],
        lanes: list[dict[str, Any]],
        upstream_lanes: list[dict[str, Any]],
        esd_blocks: dict[str, dict[str, Any]],
        board: dict[str, Any],
        add_erc: Any,
    ) -> None:
        erc = board["erc"]
        comps = board["components"]

        # 1. Single-pin floating nets from universal-netlist run_erc
        for net, pin_specs in erc.get("errors", {}).get("net.single_pin", {}).items():
            for ps in pin_specs:
                ref = ps.split(".")[0]
                if ref in involved_refs:
                    add_erc(
                        "net.single_pin",
                        "error",
                        f"信号悬空 (单端死网): {ps} 网络 {net} 未连接对端",
                        f"universal-netlist ERC 检出 {ps} 上的网络 '{net}' 仅连接了 1 个引脚，未连接至任何处理器、上拉或外设引脚。",
                        target_ref=ref,
                        target_net=net,
                    )

        # 2. Power undirected unconnected
        for net, pin_specs in erc.get("warnings", {}).get("pin.power_undirected_unconnected", {}).items():
            for ps in pin_specs:
                ref = ps.split(".")[0]
                if ref in involved_refs:
                    add_erc(
                        "pin.power_unconnected",
                        "error",
                        f"电源引脚悬空: {ps} ({net}) 未接入供电回路",
                        f"电源连接器/芯片引脚 {ps} 处于孤立网络 {net}，未与主板电源主干连通。",
                        target_ref=ref,
                        target_net=net,
                    )

        # 3. Output contention
        for net, pin_specs in erc.get("warnings", {}).get("pin.output_contention", {}).items():
            hit_ps = [ps for ps in pin_specs if ps.split(".")[0] in involved_refs]
            if hit_ps:
                ref0 = hit_ps[0].split(".")[0]
                add_erc(
                    "pin.output_contention",
                    "warning",
                    f"引脚电气冲突告警: {', '.join(hit_ps[:3])} 直连 {net}",
                    f"ERC 检出输出/NC 属性引脚 ({', '.join(hit_ps)}) 直接短接在 '{net}' 网络上，请确认芯片手册是否允许直接接地。",
                    target_ref=ref0,
                    target_net=net,
                )

        # 4. Testpoint stubs on active bridge/touch/UART chips
        stub_hits: list[str] = []
        stub_ref = ""
        for net, pin_specs in erc.get("warnings", {}).get("net.testpoint_stub", {}).items():
            ic_ps = [ps for ps in pin_specs if ps.split(".")[0] in involved_refs and not ps.startswith("TP")]
            tp_ps = [ps for ps in pin_specs if ps.startswith("TP")]
            if ic_ps:
                stub_ref = stub_ref or ic_ps[0].split(".")[0]
                stub_hits.append(f"{ic_ps[0]}({net}→{tp_ps[0] if tp_ps else 'TP'})")
        if stub_hits:
            add_erc(
                "net.testpoint_stub",
                "warning",
                f"仅引出测试点 (Stub): {stub_ref} 共 {len(stub_hits)} 个功能脚悬停于 TP",
                f"信号 {', '.join(stub_hits[:4])} 仅连接到测试点而未接入主控 SoC，若固件需要该控制/通信功能需飞线或改版。",
                target_ref=stub_ref,
            )

        # 5. Domain-specific check: Non-standard high-voltage / custom pin repurposing on standard MiniDP / USB connectors!
        for cref in iface_meta["refs"]:
            if "MINIDP" in cref.upper() or comps.get(cref, {}).get("value", "").upper() == "MDP":
                c_pins = comps.get(cref, {}).get("pins", {})
                p20_net = c_pins.get("20", {}).get("net", "")
                if "12V" in p20_net.upper() or "24V" in p20_net.upper():
                    add_erc(
                        "connector.nonstandard_hv",
                        "warning",
                        f"非标高压复用风险: {cref} Pin20 (DP_PWR) 输出 12V ({p20_net})",
                        f"标准 VESA MiniDP Pin20 定义为 3.3V/500mA，当前原理图复用为 {p20_net} (12V 供电屏专用) 且 Lane2/3 复用为 USB2.0 + RS232，严禁盲插普通消费级 MiniDP 转接线！",
                        target_ref=cref,
                        target_net=p20_net,
                    )
