import os

BASE_DIR = "/home/azureuser/memecoin_bot"

WALLETS = [
    # --- BREAKOUT (30m, age <= 8.5m) ---
    {"key": "B1", "category": "BREAKOUT", "active": True,  "icon": "💎", "label": "B1 [Breakout Core 30m]",   "db": os.path.join(BASE_DIR, "wave2_w1.db"), "notify": True, "tick_offset": 0,      "clean": False, "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    {"key": "B2", "category": "BREAKOUT", "active": True,  "icon": "🛡️", "label": "B2 [Breakout Clean 30m]",  "db": os.path.join(BASE_DIR, "wave2_w2.db"), "notify": True, "tick_offset": 200000, "clean": True,  "be_arm": 1.50, "be_floor": 1.05, "be_tag": "BE_50"},
    {"key": "B3", "category": "BREAKOUT", "active": True,  "icon": "⚡", "label": "B3 [Breakout BE35 30m]",   "db": os.path.join(BASE_DIR, "wave2_b3.db"), "notify": True, "tick_offset": 900000, "clean": True,  "be_arm": 1.35, "be_floor": 1.10, "be_tag": "BE_35"},
    # --- FRENZY (15m / Moonbag 6h) ---
    {"key": "F1", "category": "FRENZY",   "active": True,  "icon": "🔥", "label": "F1 [Frenzy Trail25 15m]",  "db": os.path.join(BASE_DIR, "wave2_w3.db"), "notify": True, "tick_offset": 300000, "frenzy_mode": "dp3",       "use_trail": True,  "moonbag": False, "mb_trail": False},
    {"key": "F2", "category": "FRENZY",   "active": True,  "icon": "🎯", "label": "F2 [Frenzy Sniper 15m]",   "db": os.path.join(BASE_DIR, "wave2_w4.db"), "notify": True, "tick_offset": 400000, "frenzy_mode": "sniper",    "use_trail": False, "moonbag": False, "mb_trail": False},
    {"key": "F3", "category": "FRENZY",   "active": True,  "icon": "☄️", "label": "F3 [Moonbag TR35 6h]",     "db": os.path.join(BASE_DIR, "wave2_w7.db"), "notify": True, "tick_offset": 700000, "frenzy_mode": "dp3",       "use_trail": True,  "moonbag": True,  "mb_trail": True},
    {"key": "F4", "category": "FRENZY",   "active": True,  "icon": "🧬", "label": "F4 [Frenzy Clean TR35]",   "db": os.path.join(BASE_DIR, "wave2_w8.db"), "notify": True, "tick_offset": 800000, "frenzy_mode": "dp3_clean", "use_trail": True,  "moonbag": True,  "mb_trail": True},
    # --- ARCHIVIO (in pausa, gestisce solo eventuali posizioni residue) ---
    {"key": "F5", "category": "FRENZY",   "active": False, "icon": "📦", "label": "F5 [Frenzy Raw · Arch]",   "db": os.path.join(BASE_DIR, "wave2_w5.db"), "notify": True, "tick_offset": 500000, "frenzy_mode": "raw",       "use_trail": True,  "moonbag": False, "mb_trail": False},
    {"key": "F6", "category": "FRENZY",   "active": False, "icon": "🌙", "label": "F6 [Moonbag 6h · Arch]",   "db": os.path.join(BASE_DIR, "wave2_w6.db"), "notify": True, "tick_offset": 600000, "frenzy_mode": "dp3",       "use_trail": True,  "moonbag": True,  "mb_trail": False},
]

WALLET_DB_NAMES = [os.path.basename(w["db"]) for w in WALLETS]
PAPER_DBS = [(w["tick_offset"], w["db"]) for w in WALLETS]
