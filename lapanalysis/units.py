"""
Display units.

Everything inside the analysis stays metric — speeds in km/h, distances in
meters — so thresholds, comparisons and stored metrics never change meaning.
Conversion happens only at the point text or an axis is produced. Mixing
display units into the analysis is how tools end up with a threshold that is
6 m on one machine and 5 m on another.
"""

from __future__ import annotations

from dataclasses import dataclass

MPH_PER_KMH = 0.621371
FT_PER_M = 3.280840
MI_PER_M = 0.000621371


@dataclass(frozen=True)
class UnitSystem:
    name: str
    speed_label: str          # axis / column label for speed
    dist_label: str           # axis / column label for distance
    _speed_k: float           # from km/h
    _dist_k: float            # from meters

    # ---- numeric conversion (input is always km/h or meters) --------------
    def spd(self, kmh: float) -> float:
        return kmh * self._speed_k

    def d_inv(self, value: float) -> float:
        """Back from display distance to metres.

        Needed whenever a value comes *from* the interface rather than going to
        it — clicking a plot gives a number in whatever the axis is showing.
        """
        return float(value) / self._dist_k

    def d(self, m: float) -> float:
        return m * self._dist_k

    # ---- formatted strings ------------------------------------------------
    def spd_s(self, kmh: float, dp: int = 1) -> str:
        return f"{self.spd(kmh):.{dp}f} {self.speed_label}"

    def d_s(self, m: float, dp: int = 0) -> str:
        return f"{self.d(m):.{dp}f} {self.dist_label}"

    def d_abs_s(self, m: float, dp: int = 0) -> str:
        """Magnitude only — for phrases that already say earlier/later."""
        return f"{abs(self.d(m)):.{dp}f} {self.dist_label}"

    def length_s(self, m: float) -> str:
        """Lap-scale distance: meters or miles, not thousands of feet."""
        if self.name == "imperial":
            return f"{m * MI_PER_M:.2f} mi"
        return f"{m:.0f} m"


    # ---- engine / car channels: pressure and temperature -------------------
    # Logged values stay in the file's own unit; only display converts. Metric shows a metric
    # pressure as logged (kPa or bar — whichever the logger chose) and psi as kPa; imperial shows psi.
    def channel_unit(self, file_unit: str) -> str:
        kind, unit = channel_kind(file_unit)
        if kind == "pressure":
            if self.name == "imperial":
                return "psi"
            return "kPa" if unit == "psi" else file_unit
        if kind == "temp":
            return "°F" if self.name == "imperial" else "°C"
        return file_unit

    def channel(self, values, file_unit: str):
        """values in file_unit -> values in channel_unit(file_unit)."""
        kind, unit = channel_kind(file_unit)
        if kind == "pressure":
            kpa = values * PRESSURE_TO_KPA[unit]
            if self.name == "imperial":
                return kpa / PRESSURE_TO_KPA["psi"]
            return kpa if unit == "psi" else values
        if kind == "temp":
            c = values if unit == "c" else (values - 32.0) / 1.8
            return c * 1.8 + 32.0 if self.name == "imperial" else c
        return values


PRESSURE_TO_KPA = {"kpa": 1.0, "bar": 100.0, "mbar": 0.1, "hpa": 0.1, "psi": 6.894757}


def channel_kind(file_unit) -> tuple:
    """('pressure', 'kpa'|'bar'|…) / ('temp', 'c'|'f') / (None, None) from a column's unit string."""
    u = str(file_unit or "").strip().lower().replace("°", "").replace("deg", "").strip()
    if u in PRESSURE_TO_KPA:
        return "pressure", u
    if u in ("c", "celsius"):
        return "temp", "c"
    if u in ("f", "fahrenheit"):
        return "temp", "f"
    return None, None


METRIC = UnitSystem("metric", "km/h", "m", 1.0, 1.0)
IMPERIAL = UnitSystem("imperial", "mph", "ft", MPH_PER_KMH, FT_PER_M)

SYSTEMS = {"metric": METRIC, "imperial": IMPERIAL}


def get(name: str) -> UnitSystem:
    return SYSTEMS.get(str(name).lower(), METRIC)
