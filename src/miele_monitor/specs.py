"""Buyer requirements read from the text and the model code: heat pump, built-in, capacity, front loading.

Each check answers True, False or None (not stated). Only a clear False drops a listing; None becomes a
"to check" note, because most second-hand listings leave these details out.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from miele_monitor.classify import norm
from miele_monitor.config import Requirements
from miele_monitor.models import Listing
from miele_monitor.year import code_brand

_KG = re.compile(r"(?<![\d.,-])(\d{1,2})(?:[.,]\d)?\s?kg\b")
_HEAT_PUMP = re.compile(r"pompe [aà] chaleur|warmtepomp|heat ?pump|w[aä]rmepumpe|\bwp\b|ecospeed")
_NOT_HEAT_PUMP = re.compile(r"condens|[ée]vacuation|luchtafvoer|afvoerdroger|\bvented\b|\bvent[ée]\b")
# Bosch 2018/2019 catalogue: WTW, WTR, WTH and WTY are heat pump dryers, WTG and WTN condenser dryers.
# WTX was presented in 2019 and WQ*/WR* are listed by Belgian shops as heat pump dryers.
_BOSCH_HP = ("WTW", "WTR", "WTH", "WTY", "WTX", "WQA", "WQB", "WQG", "WQN", "WRB")
_BOSCH_CONDENSER = ("WTG", "WTN")
_BUILT_IN = re.compile(r"encastr|int[ée]gr(?:[ée]|able)|inbouw|integreerbaar|built[ -]?in|integrated|\bsc?vi\b|\bsci\b")
_FREE_STANDING = re.compile(r"pose libre|vrijstaand|free ?standing|\bg ?\d{4} sc\b")  # Miele "G 5611 SC"
_TOP_LOADER = re.compile(r"bovenla[ad]|chargement (?:par le )?(?:haut|dessus)|top ?load|toplader")


@dataclass
class SpecCheck:
    dropped: str | None = None
    to_check: list[str] = field(default_factory=list)  # French, shown on the sticker and in the list


def capacity_kg(text: str) -> int | None:
    """The largest plausible drum size. Weights such as "75 kg" are ignored."""
    sizes = [int(m) for m in _KG.findall(norm(text)) if 4 <= int(m) <= 17]
    return max(sizes) if sizes else None


def is_heat_pump(text: str, code: str | None) -> bool | None:
    if code and code_brand(code) == "bosch":
        if code.startswith(_BOSCH_HP):
            return True
        if code.startswith(_BOSCH_CONDENSER):
            return False
    t = norm(text)
    if _HEAT_PUMP.search(t):
        return True
    return False if _NOT_HEAT_PUMP.search(t) else None


def is_built_in(text: str, code: str | None) -> bool | None:
    if code and code_brand(code) == "bosch" and code[0] == "S":
        # Third letter: S free-standing; V, I, U, H, E, T built-in or built-under.
        return code[2] != "S"
    t = norm(text)
    if _BUILT_IN.search(t):
        return True
    return False if _FREE_STANDING.search(t) else None


def check_specs(listing: Listing, typ: str, code: str | None, rq: Requirements) -> SpecCheck:
    text = f"{listing.text}\n{listing.photo_text}"
    out = SpecCheck()
    if typ in ("washer", "washer_dryer"):
        kg = capacity_kg(text)
        if rq.max_capacity_kg is not None and kg is not None and kg > rq.max_capacity_kg:
            out.dropped = f"spec: {kg} kg > {rq.max_capacity_kg:g} kg"
        elif rq.front_loading_only and (_TOP_LOADER.search(norm(listing.title))
                                        or (code or "").startswith(("WOT", "WOR"))):
            out.dropped = "spec: top loader"
    elif typ == "dryer" and rq.dryer_heat_pump_only:
        hp = is_heat_pump(text, code)
        if hp is False:
            out.dropped = "spec: not a heat pump dryer"
        elif hp is None:
            out.to_check.append("pompe à chaleur à vérifier")
    elif typ == "dishwasher" and rq.dishwasher_built_in_only:
        built = is_built_in(text, code)
        if built is False:
            out.dropped = "spec: free-standing dishwasher"
        elif built is None:
            out.to_check.append("encastrable à vérifier")
    return out
