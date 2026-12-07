import os

BASE_DIR = "/home/azureuser/memecoin_bot"

WALLETS = [
    {"key": "W1", "icon": "🤖", "label": "W1 [Base 25m 10€]", "db": os.path.join(BASE_DIR, "wave2_w1.db"), "notify": True, "tick_offset": 0},
    {"key": "W2", "icon": "🧪", "label": "W2 [Scale3T 25m 10€]", "db": os.path.join(BASE_DIR, "wave2_w2.db"), "notify": False, "tick_offset": 200000},
    {"key": "W3", "icon": "⚖️", "label": "W3 [Tier 5/10/15€ 25m]", "db": os.path.join(BASE_DIR, "wave2_w3.db"), "notify": False, "tick_offset": 300000},
    {"key": "W4", "icon": "🎯", "label": "W4 [PresetB 25m 10€]", "db": os.path.join(BASE_DIR, "wave2_w4.db"), "notify": False, "tick_offset": 400000},
    {"key": "W5", "icon": "⚡", "label": "W5 [Retail+DP 15m 10€]", "db": os.path.join(BASE_DIR, "wave2_w5.db"), "notify": True, "tick_offset": 500000},
    {"key": "W6", "icon": "🔥", "label": "W6 [RetailFrenzy 15m SL-20%]", "db": os.path.join(BASE_DIR, "wave2_w6.db"), "notify": True, "tick_offset": 600000},
    {"key": "W7", "icon": "💎", "label": "W7 [Breakout25k 30m SL25+BE50]", "db": os.path.join(BASE_DIR, "wave2_w7.db"), "notify": True, "tick_offset": 700000},
]

WALLET_DB_NAMES = [os.path.basename(w["db"]) for w in WALLETS]
PAPER_DBS = [(w["tick_offset"], w["db"]) for w in WALLETS]
