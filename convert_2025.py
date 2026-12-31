import csv
import re
import openpyxl

wb = openpyxl.load_workbook("2025 NFL Loser Pool.xlsx", data_only=True)
TEAM_NORM = {"TAM": "TB", "WSH": "WAS", "JAC": "JAX", "LA": "LAR"}

# Column index (1-based) -> NFL week number in your 2025 layout
# E(5)..R(18) = Weeks 1..14; S-T(19-20) = Wk 15; U-V(21-22) = Wk 16; W-X(23-24) = Wk 17; Y-Z(25-26) = Wk 18
# AA-AF(27-32) = Wk 19 (WC); AG-AJ(33-36) = Wk 20 (DIV); AK-AL(37-38) = Wk 21 (CONF); AM(39) = Wk 22 (SB)
COL_TO_WEEK = {
    5: 1, 6: 2, 7: 3, 8: 4, 9: 5, 10: 6, 11: 7, 12: 8, 13: 9, 14: 10, 15: 11, 16: 12, 17: 13, 18: 14,
    19: 15, 20: 15, 21: 16, 22: 16, 23: 17, 24: 17, 25: 18, 26: 18,
    27: 19, 28: 19, 29: 19, 30: 19, 31: 19, 32: 19,
    33: 20, 34: 20, 35: 20, 36: 20,
    37: 21, 38: 21,
    39: 22,
}

def is_red_fill(cell) -> bool:
    fill = cell.fill
    if not fill or not fill.fill_type:
        return False
    rgb = (fill.start_color.rgb or "").upper()
    if len(rgb) >= 6:
        r, g, b = int(rgb[-6:-4], 16), int(rgb[-4:-2], 16), int(rgb[-2:], 16)
        return r > 170 and g < 130 and b < 130
    return False

def parse_podium_note(row_vals: list) -> tuple[str, str]:
    joined = " ".join(str(v or "") for v in row_vals)
    money_m = re.search(r"\$([0-9]+(?:\.[0-9]+)?)", joined)
    money_str = money_m.group(1) if money_m else ""
    for label in [
        "1st, 2nd, & 3rd Place Loser",
        "1st & 2nd Place Loser",
        "2nd & 3rd Place Loser",
        "1st Place Loser",
        "2nd Place Loser",
        "3rd Place Loser",
    ]:
        if label.lower() in joined.lower():
            return label, money_str
    return "Eliminated", money_str

out_rows = []
for sheet_name, game_type in [("Main", "Main"), ("2nd Chance", "2nd_Chance")]:
    ws = wb[sheet_name] if sheet_name in wb.sheetnames else wb.worksheets[0 if game_type == "Main" else 1]
    for r_idx in range(1, ws.max_row + 1):
        email = str(ws.cell(r_idx, 2).value or "").strip().lower()
        if "@" not in email:
            continue
        row_vals = [ws.cell(r_idx, c).value for c in range(1, ws.max_column + 1)]
        b_status, money_won = parse_podium_note(row_vals)

        for col_idx, wk_num in COL_TO_WEEK.items():
            cell = ws.cell(r_idx, col_idx)
            raw_pick = str(cell.value or "").strip().upper()
            if not raw_pick or raw_pick in ("-", "—"):
                continue
            is_so = "*" in raw_pick
            clean_tm = raw_pick.replace("*", "").strip()
            clean_tm = TEAM_NORM.get(clean_tm, clean_tm)
            if is_so:
                clean_tm = f"{clean_tm}_SO"

            pick_state = "Incorrect" if is_red_fill(cell) else "Correct"
            out_rows.append([2025, game_type, email, wk_num, clean_tm, pick_state, b_status, money_won])

with open("2025_historical_picks.csv", "w", newline="", encoding="utf-8") as f:
    writer = csv.writer(f)
    writer.writerow(["season", "game_type", "email", "week", "team_picked", "pick_state", "bracket_status", "money_won"])
    writer.writerows(out_rows)

print(f"Wrote {len(out_rows)} historical pick rows to 2025_historical_picks.csv")
