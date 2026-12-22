import os

BASE_DIR = "/home/azureuser/memecoin_bot"

WALLETS = [
    # --- BREAKOUT (30m, age <= 8.5m) ---
    {"key": "B1", "category": "BREAKOUT", "active": True,  "icon": "💎", "label": "B1 [Breakout Core 30m]",   "db": os.path.join(BASE_DIR, "wave2_w1.db"), "notify": True, "tick_offset": 0,      "clean": False, "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    {"key": "B2", "category": "BREAKOUT", "active": True,  "icon": "🛡️", "label": "B2 [Breakout Clean 30m]",  "db": os.path.join(BASE_DIR, "wave2_w2.db"), "notify": True, "tick_offset": 200000, "clean": True,  "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    {"key": "B3", "category": "BREAKOUT", "active": True,  "icon": "⚡", "label": "B3 [Breakout BE35 30m]",   "db": os.path.join(BASE_DIR, "wave2_b3.db"), "notify": True, "tick_offset": 900000, "clean": True,  "be_arm": 1.35, "be_floor": 1.10, "be_tag": "BE_35"},
    {"key": "B4", "category": "BREAKOUT", "active": True,  "icon": "🌌", "label": "B4 [Core No-AM]",          "db": os.path.join(BASE_DIR, "wave2_b4.db"), "notify": True, "tick_offset": 1200000, "no_am": True, "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    {"key": "B5", "category": "BREAKOUT", "active": True,  "icon": "🦉", "label": "B5 [Clean No-AM]",         "db": os.path.join(BASE_DIR, "wave2_b5.db"), "notify": True, "tick_offset": 1300000, "clean": True, "no_am": True, "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    {"key": "B6", "category": "BREAKOUT", "active": True,  "icon": "⚖️", "label": "B6 [Clean VarSize]",       "db": os.path.join(BASE_DIR, "wave2_b6.db"), "notify": True, "tick_offset": 1500000, "clean": True, "size_mode": "am_vl", "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    # --- CONFIRM (30m, conf +3m) ---
    {"key": "C1", "category": "CONFIRM",  "active": True,  "icon": "🔎", "label": "C1 [Breakout Conf +3m]",   "db": os.path.join(BASE_DIR, "wave2_c1.db"), "notify": True, "tick_offset": 1000000, "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    # --- BOOST (30m, young <=15m) ---
    {"key": "K1", "category": "BOOST",    "active": True,  "icon": "🚀", "label": "K1 [Boost Young]",         "db": os.path.join(BASE_DIR, "wave2_k1.db"), "notify": True, "tick_offset": 1100000, "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    {"key": "K2", "category": "BOOST",    "active": True,  "icon": "💥", "label": "K2 [Combo DP+Boost]",      "db": os.path.join(BASE_DIR, "wave2_k2.db"), "notify": True, "tick_offset": 1400000, "boost_mode": "combo", "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    # --- FRENZY 3.4 (Veritas + L15 + A30 + Age>=10m | A/B NoAge & NoVer) ---
    {"key": "F1", "category": "FRENZY",   "active": True,  "icon": "🔥", "label": "F1 [Frenzy 3.4 15m]",      "db": os.path.join(BASE_DIR, "wave2_w3.db"), "notify": True, "tick_offset": 300000, "frenzy_mode": "w33_core",  "use_trail": True,  "moonbag": False, "mb_trail": False},
    {"key": "F2", "category": "FRENZY",   "active": True,  "icon": "🎯", "label": "F2 [Frenzy 3.4 NoAge]",    "db": os.path.join(BASE_DIR, "wave2_w4.db"), "notify": True, "tick_offset": 400000, "frenzy_mode": "w33_noage", "use_trail": True,  "moonbag": True,  "mb_trail": True},
    {"key": "F3", "category": "FRENZY",   "active": True,  "icon": "☄️", "label": "F3 [Frenzy 3.4 MB35]",     "db": os.path.join(BASE_DIR, "wave2_w7.db"), "notify": True, "tick_offset": 700000, "frenzy_mode": "w33_core",  "use_trail": True,  "moonbag": True,  "mb_trail": True},
    {"key": "F4", "category": "FRENZY",   "active": True,  "icon": "🧬", "label": "F4 [Frenzy 3.4 NoVer]",    "db": os.path.join(BASE_DIR, "wave2_w8.db"), "notify": True, "tick_offset": 800000, "frenzy_mode": "w33_nover", "use_trail": True,  "moonbag": True,  "mb_trail": True},
    # --- ARCHIVIO (in pausa, gestisce solo eventuali posizioni residue) ---
    {"key": "F5", "category": "FRENZY",   "active": False, "icon": "📦", "label": "F5 [Frenzy Raw · Arch]",   "db": os.path.join(BASE_DIR, "wave2_w5.db"), "notify": True, "tick_offset": 500000, "frenzy_mode": "raw",       "use_trail": True,  "moonbag": False, "mb_trail": False},
    {"key": "F6", "category": "FRENZY",   "active": False, "icon": "🌙", "label": "F6 [Moonbag 6h · Arch]",   "db": os.path.join(BASE_DIR, "wave2_w6.db"), "notify": True, "tick_offset": 600000, "frenzy_mode": "dp3",       "use_trail": True,  "moonbag": True,  "mb_trail": False},
]

WALLET_DB_NAMES = [os.path.basename(w["db"]) for w in WALLETS]
PAPER_DBS = [(w["tick_offset"], w["db"]) for w in WALLETS]
