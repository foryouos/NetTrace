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


def extract_gpio_tag(pin_name: str, net_name: str = "") -> str | None:
    """Extract software-engineer friendly GPIO / PWM / I2C / UART identifier."""
    combined = f"{pin_name} {net_name}"
    m = re.search(r"\b(GPIO[_\-]?\d+[A-Z0-9_]*)\b", combined, re.IGNORECASE)
    if m:
        return m.group(1).upper()
    m = re.search(r"\b(DISP_PWM\d+|PWM\d+[A-Z0-9_]*)\b", combined, re.IGNORECASE)
    if m:
        return m.group(1).upper()
    for kw in ["DSI_LCM_RST", "LCM_RST", "USB0_DRV_VBUS", "USB1_DRV_VBUS", "USB2_DRV_VBUS", "USB0_VBUS_VALID", "EDP_TX_HPD", "DP_TX_HPD", "CMMPDN0", "CMMRST0", "PWRKEY", "SYSRST_B", "HOMEKEY"]:
        if kw in pin_name.upper():
            return pin_name.upper()
    m = re.search(r"\b(SCL\d+|SDA\d+|UART\d+_[TR]XD|GBE_INTR|GBE_MDC|GBE_MDIO)\b", pin_name, re.IGNORECASE)
    if m:
        return m.group(1).upper()
    return None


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

        for ref, comp in sorted(comps.items()):
            if ref in handled or roles.get(ref) != "connector":
                continue
            # Skip internal JTAG / SW-JTAG / RTC battery 2-pin if minor, or keep real external interfaces
            u = f"{ref} {comp.get('value','')} {comp.get('description','')} {self._page_of(ref, pagemap)}".upper()
            if any(skip_k in u for skip_k in ["SW-JTAG", "TESTPOINT", "BATTERY"]) or ref in {"RTC1"}:
                continue
            # Skip minor RF U.FL coaxial sockets unless user wants RF; keep primary interfaces prominent and RF at bottom
            meta = self._describe_single_connector(ref, comp, pagemap)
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

    def _describe_single_connector(self, ref: str, comp: dict[str, Any], pagemap: dict[str, Any]) -> dict[str, Any]:
        val = comp.get("value", "")
        desc = comp.get("description", "")
        pg = self._page_of(ref, pagemap)
        npins = len(comp.get("pins", {}))
        u = f"{ref} {val} {desc} {pg}".upper()

        if "EDP" in ref.upper() or "EDP" in pg.upper():
            return {"id": ref, "refs": [ref], "category": "display", "icon": "display", "name": "eDP 显示接口", "badgeSub": f"{ref} · 30-Pin FPC ({val})", "priority": 100}
        if "MINIDP" in u or "MDP" in val.upper():
            return {"id": ref, "refs": [ref], "category": "display", "icon": "minidp", "name": "MiniDP 显示接口", "badgeSub": f"{ref} · 20-Pin mDP", "priority": 96}
        if "HDMI" in u:
            return {"id": ref, "refs": [ref], "category": "display", "icon": "display", "name": f"HDMI 显示接口 ({ref})", "badgeSub": f"{ref} · {npins}-Pin", "priority": 95}
        if "USB-C" in u or "TYPE_C" in u or "TYPE-C" in u:
            return {"id": ref, "refs": [ref], "category": "usb", "icon": "usbc", "name": "USB Type-C / DP 接口", "badgeSub": f"{ref} · Full-Featured Type-C", "priority": 93}
        if "USB" in ref.upper() or "USB PORT" in pg.upper():
            return {"id": ref, "refs": [ref], "category": "usb", "icon": "usb", "name": f"USB 2.0 接口 ({ref})", "badgeSub": f"{ref} · 双层 Type-A ({val})", "priority": 89}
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
        return {"id": ref, "refs": [ref], "category": "other", "icon": "conn", "name": f"对外扩展接口 ({ref})", "badgeSub": f"{ref} · {val or f'{npins}-Pin'}", "priority": 50}

    def get_interface_trace(self, schematic_path: str, interface_id: str) -> dict[str, Any]:
        board = self.load_schematic(schematic_path)
        for iface in board["interfaces"]:
            if iface["id"].upper() == interface_id.upper():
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

        # Build clean SoC & Connector summary blocks
        soc_comp = comps.get(soc_ref, {}) if soc_ref else {}
        soc_pages = sorted({p["pageCode"] for p in pagemap.get("part_pages", {}).get(soc_ref or "", [])})
        conn_primary = conn_refs[0]
        conn_pg_info = (pagemap.get("part_pages", {}).get(conn_primary) or [{}])[0]

        return {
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
                    gpio_tag = extract_gpio_tag(pname, cur_net) or pname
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
                    # Skip weak pull-ups/pull-downs (>= 2K) going to power rails; allow series resistors (0Ω, 22Ω, 33Ω, 100Ω, 1K)
                    if self._is_pullup_resistor_to_rail(ref, cur_net, comps, nets):
                        continue
                    for op, oinfo in c_pins.items():
                        onet = oinfo.get("net", "")
                        if onet and onet not in visited and not is_ground_net(onet) and onet != "NC":
                            visited.add(onet)
                            visited_pages.add(self._page_code_of(ref, pagemap))
                            queue.append((onet, passives + [{"refdes": ref, "kind": r_role, "value": val_str}], mosfets))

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
        is_bl_sig = any(k in u_sig for k in ["BL_EN", "BLKEN", "BL_PWM", "PWM_DIM", "BKLT"])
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
        category = "diff" if pol or any(k in u_sig for k in ["TX", "RX", "AUX", "DATA", "CSI", "DSI", "MDI", "CLK", "MCLK"]) else "ctrl"
        color = "blue" if category == "diff" else "purple"

        if is_bl_sig:
            category = "gpio"
            color = "amber" if "PWM" in u_sig else "green"
        elif is_hpd_sig:
            category = "ctrl"
            color = "purple"

        if hit_soc:
            gpio_tag = extract_gpio_tag(hit_soc["pinName"], hit_soc["net"])
            if gpio_tag and (not pol or "UART" in gpio_tag or "SCL" in gpio_tag or "SDA" in gpio_tag):
                if "GPIO" in gpio_tag or "PWM" in gpio_tag or "RST" in gpio_tag or "DRV_VBUS" in gpio_tag:
                    if not is_hpd_sig:
                        category = "gpio"
                        color = "amber" if "PWM" in gpio_tag else "green"
                role_txt = "背光调光 (PWM)" if "PWM" in (gpio_tag + u_sig) else (
                    "背光使能 (BL_EN)" if is_bl_sig else (
                        "热插拔/状态检测" if is_hpd_sig else "GPIO / 接口控制"
                    )
                )
                gpio_pill = {
                    "gpio": gpio_tag,
                    "ball": hit_soc["ball"],
                    "net": hit_soc["net"],
                    "label": f"{gpio_tag} ({hit_soc['ball']}) · {hit_soc['net']}",
                    "sublabel": role_txt,
                }
                if gpio_tag not in seen_gpios and ("GPIO" in gpio_tag or "PWM" in gpio_tag or "RST" in gpio_tag or "HPD" in gpio_tag or "UART" in gpio_tag or "SCL" in gpio_tag or "SDA" in gpio_tag):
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
            "subType": "diff_pair" if pol else "signal",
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

            if blocked_by_sibling:
                continue

            shifter = None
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
            cat = "diff" if pol or any(k in u_sig for k in ["DSI", "CSI", "RXD", "TXD", "RGMII", "GBE_TX", "GBE_RX", "DP", "DM"]) else "ctrl"
            col = "blue" if cat == "diff" else "purple"

            gpio_pill = None
            if hit_soc:
                gpio_tag = extract_gpio_tag(hit_soc["pinName"], hit_soc["net"])
                if gpio_tag and not pol:
                    if any(k in gpio_tag for k in ["GPIO", "RST", "CMMPDN", "DRV_VBUS"]):
                        cat = "gpio" if "INT" not in u_sig and "IRQ" not in u_sig else "ctrl"
                        col = "green" if cat == "gpio" else "purple"
                    role_txt = (
                        "桥片中断/HPD上报" if ("INT" in u_sig or "IRQ" in u_sig) else
                        ("桥片硬件复位 (RST)" if "RST" in (u_sig + gpio_tag) else
                         ("I2C 配置总线" if ("SCL" in gpio_tag or "SDA" in gpio_tag) else f"{bref} 控制引脚"))
                    )
                    gpio_pill = {
                        "gpio": gpio_tag,
                        "ball": hit_soc["ball"],
                        "net": hit_soc["net"],
                        "label": f"{gpio_tag} ({hit_soc['ball']}) · {hit_soc['net']}",
                        "sublabel": role_txt,
                    }
                    if gpio_tag not in seen_gpios:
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
                "via": [], "shifter": None, "note": "",
            }
            tr = self._trace_control_to_soc(net, {ref}, board, visited_pages)
            if tr:
                c["state"] = "gpio"
                c["gpio"] = tr["gpioTag"]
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
                notes.append(f"{c['pinName']}（{c['role']}）由 {c['gpio']} ({c['ball']}) 控制{via}，BSP 需配置该 GPIO")
            elif c["state"] == "gpio" and c["role"] == "mode":
                via = f" 经 {c['shifter'].get('label', '')}" if c.get("shifter") else ""
                notes.append(f"{c['pinName']}（模式/通道选择）由 {c['gpio']} ({c['ball']}) 控制{via}，BSP 需按接口功能配置该 GPIO")
            elif c["state"] == "gpio" and c["role"] == "irq":
                notes.append(f"{c['pinName']}（中断）→ {c['gpio']} ({c['ball']})，BSP 需配置中断")
            elif c["state"] == "gpio" and c["role"] == "config":
                notes.append(f"{c['pinName']}（配置总线）→ {c['gpio']} ({c['ball']})")
            elif c["state"] in ("fixed_high", "fixed_low"):
                notes.append(f"{c['pinName']}（{c['role']}）固定电平: {c['note']}")
        # dedupe preserving order
        dedup: list[str] = []
        for n in notes:
            if n not in dedup:
                dedup.append(n)
        return supplies, controls, dedup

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
