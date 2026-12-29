import os

BASE_DIR = "/home/azureuser/memecoin_bot"

WALLETS = [
    # --- BREAKOUT (30m, age <= 8.5m) ---
    {"key": "B1",      "category": "BREAKOUT", "active": True,  "icon": "💎", "label": "B1 [Breakout Core 30m]",          "db": os.path.join(BASE_DIR, "wave2_w1.db"),          "notify": True, "tick_offset": 0,       "clean": False, "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    {"key": "B2",      "category": "BREAKOUT", "active": True,  "icon": "🛡️", "label": "B2 [Breakout Clean 30m]",         "db": os.path.join(BASE_DIR, "wave2_w2.db"),          "notify": True, "tick_offset": 200000,  "clean": True,  "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    {"key": "B5",      "category": "BREAKOUT", "active": True,  "icon": "🦉", "label": "B5 [Clean No-AM]",                "db": os.path.join(BASE_DIR, "wave2_b5.db"),          "notify": True, "tick_offset": 1300000, "clean": True,  "no_am": True, "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    {"key": "B6",      "category": "BREAKOUT", "active": True,  "icon": "⚖️", "label": "B6 [Clean VarSize]",              "db": os.path.join(BASE_DIR, "wave2_b6.db"),          "notify": True, "tick_offset": 1500000, "clean": True,  "size_mode": "am_vl", "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    {"key": "B5_REAL", "category": "BREAKOUT", "active": True,  "icon": "🧪", "label": "B5_REAL [Shadow Delay+Cap3%]",    "db": os.path.join(BASE_DIR, "wave2_b5_real.db"),     "notify": True, "tick_offset": 1600000, "clean": True,  "no_am": True, "shadow_delay": True, "shadow_delay_sec": 2.7, "slippage_cap_pct": 3.0, "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    # --- BOOST (30m) ---
    {"key": "K1",          "category": "BOOST", "active": True, "icon": "🚀", "label": "K1 [Boost Young]",                "db": os.path.join(BASE_DIR, "wave2_k1.db"),          "notify": True, "tick_offset": 1100000, "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    {"key": "K2",          "category": "BOOST", "active": True, "icon": "💥", "label": "K2 [Combo DP+Boost]",             "db": os.path.join(BASE_DIR, "wave2_k2.db"),          "notify": True, "tick_offset": 1400000, "boost_mode": "combo", "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    {"key": "K2_CURVE120", "category": "BOOST", "active": True, "icon": "🧭", "label": "K2_CURVE120 [Combo Curve>=120s]", "db": os.path.join(BASE_DIR, "wave2_k2_curve120.db"), "notify": True, "tick_offset": 1700000, "boost_mode": "combo", "min_curve_sec": 120.0, "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    {"key": "K2_REAL",     "category": "BOOST", "active": True, "icon": "🛰️", "label": "K2_REAL [Combo Shadow Cap3%]",    "db": os.path.join(BASE_DIR, "wave2_k2_real.db"),     "notify": True, "tick_offset": 1900000, "boost_mode": "combo", "shadow_delay": True, "shadow_delay_sec": 2.7, "slippage_cap_pct": 3.0, "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    # --- FRENZY (v4) ---
    {"key": "F2",    "category": "FRENZY", "active": True, "icon": "🎯", "label": "F2 [Frenzy NoAge]",                  "db": os.path.join(BASE_DIR, "wave2_w4.db"),          "notify": True, "tick_offset": 400000,  "frenzy_mode": "w33_noage", "use_trail": True, "moonbag": True,  "mb_trail": True},
    {"key": "F2_V4", "category": "FRENZY", "active": True, "icon": "🔱", "label": "F2_V4 [Frenzy 15m Imp<4% NoDng]",    "db": os.path.join(BASE_DIR, "wave2_f2_v4.db"),       "notify": True, "tick_offset": 1800000, "frenzy_mode": "w33_noage", "use_trail": True, "moonbag": False, "mb_trail": False, "max_entry_impact_pct": 4.0, "block_snow_dng_sec": 1800.0},
    # --- WAKE-UP (60m, 06-12 Europe/Rome, TP3x / SL25 / TIME_60M) ---
    {"key": "W1_WAKE", "category": "WAKE", "active": True, "icon": "🌅", "label": "W1_WAKE [Dormancy->Wake 06-12]",     "db": os.path.join(BASE_DIR, "wave2_w1_wake.db"),     "notify": True, "tick_offset": 2000000, "max_entry_impact_pct": 3.0, "impact_inclusive": True, "impact_nm_reason": "WAKE_IMP_GT_3", "gate_target": 30},
    # --- ARCHIVIO (in pausa, gestisce solo eventuali posizioni residue) ---
    {"key": "B3", "category": "BREAKOUT", "active": False, "icon": "⚡", "label": "B3 [Breakout BE35 · Arch]",  "db": os.path.join(BASE_DIR, "wave2_b3.db"), "notify": True, "tick_offset": 900000,  "clean": True,  "be_arm": 1.35, "be_floor": 1.10, "be_tag": "BE_35"},
    {"key": "B4", "category": "BREAKOUT", "active": False, "icon": "🌌", "label": "B4 [Core No-AM · Arch]",     "db": os.path.join(BASE_DIR, "wave2_b4.db"), "notify": True, "tick_offset": 1200000, "no_am": True,  "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    {"key": "C1", "category": "CONFIRM",  "active": False, "icon": "🔎", "label": "C1 [Conf +3m · Arch]",       "db": os.path.join(BASE_DIR, "wave2_c1.db"), "notify": True, "tick_offset": 1000000, "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    {"key": "F1", "category": "FRENZY",   "active": False, "icon": "🔥", "label": "F1 [Frenzy 15m · Arch]",     "db": os.path.join(BASE_DIR, "wave2_w3.db"), "notify": True, "tick_offset": 300000,  "frenzy_mode": "w33_core",  "use_trail": True, "moonbag": False, "mb_trail": False},
    {"key": "F3", "category": "FRENZY",   "active": False, "icon": "☄️", "label": "F3 [Frenzy MB35 · Arch]",    "db": os.path.join(BASE_DIR, "wave2_w7.db"), "notify": True, "tick_offset": 700000,  "frenzy_mode": "w33_core",  "use_trail": True, "moonbag": True,  "mb_trail": True},
    {"key": "F4", "category": "FRENZY",   "active": False, "icon": "🧬", "label": "F4 [Frenzy NoVer · Arch]",   "db": os.path.join(BASE_DIR, "wave2_w8.db"), "notify": True, "tick_offset": 800000,  "frenzy_mode": "w33_nover", "use_trail": True, "moonbag": True,  "mb_trail": True},
    {"key": "F5", "category": "FRENZY",   "active": False, "icon": "📦", "label": "F5 [Frenzy Raw · Arch]",     "db": os.path.join(BASE_DIR, "wave2_w5.db"), "notify": True, "tick_offset": 500000,  "frenzy_mode": "raw",       "use_trail": True, "moonbag": False, "mb_trail": False},
    {"key": "F6", "category": "FRENZY",   "active": False, "icon": "🌙", "label": "F6 [Moonbag 6h · Arch]",     "db": os.path.join(BASE_DIR, "wave2_w6.db"), "notify": True, "tick_offset": 600000,  "frenzy_mode": "dp3",       "use_trail": True, "moonbag": True,  "mb_trail": False},
]

WALLET_DB_NAMES = [os.path.basename(w["db"]) for w in WALLETS]
PAPER_DBS = [(w["tick_offset"], w["db"]) for w in WALLETS]
