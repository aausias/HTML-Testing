"""Orquestador de la rutina diaria del dashboard de acciones.

Flujo:
  1. Carga posiciones de IBKR (Flex Web Service) y, si hubiera, de Revolut (config/CSV)
  2. Consolida por ticker
  3. Descarga precios (Stooq) y noticias (RSS) por acción
  4. Genera insights ("qué podría pasar")
  5. Renderiza el HTML -> docs/index.html (web)
  6. Envía el email (si está habilitado)
"""
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

import ibkr_flex
import insights
import market_data
import news as news_mod
import portfolio
import render
import revolut
from config import load_config
from emailer import send_email
from names import name_for

_SNAPSHOT = os.path.join(os.path.dirname(__file__), "..", "data", "holdings_snapshot.json")
_NOTES = os.path.join(os.path.dirname(__file__), "..", "data", "notes.json")
_LAST_SENT = os.path.join(os.path.dirname(__file__), "..", "data", "last_sent.txt")


def _guard_active():
    return os.getenv("SCHEDULE_GUARD", "").lower() in ("1", "true", "yes")


def _now_local():
    from zoneinfo import ZoneInfo
    return dt.datetime.now(ZoneInfo(os.getenv("TARGET_TZ", "Europe/Madrid")))


def _already_sent_today():
    try:
        today = _now_local().date().isoformat()
        return os.path.exists(_LAST_SENT) and open(_LAST_SENT, encoding="utf-8").read().strip() == today
    except Exception:
        return False


def _should_skip_now():
    """Envía UNA sola vez al día (sello en data/last_sent.txt).

    - Disparo puntual a las 10:00 (rutina externa vía workflow_dispatch): envía,
      salvo que ya se haya enviado hoy. FORCE_SEND=true lo fuerza (pruebas).
    - Cron de GitHub (respaldo, suele llegar tarde): solo si es >= TARGET_HOUR
      local y nadie envió todavía hoy.
    """
    if os.getenv("FORCE_SEND", "").lower() in ("1", "true", "yes"):
        return False
    if _already_sent_today():
        print("[schedule] ya enviado hoy; se omite.")
        return True
    if not _guard_active():
        return False
    try:
        hour = int(os.getenv("TARGET_HOUR", "10"))
        now = _now_local()
        if now.hour < hour:
            print(f"[schedule] {now:%H:%M} < {hour:02d}:00 objetivo; aún no toca.")
            return True
    except Exception as e:
        print(f"[schedule] guard no aplicable ({e}); se continúa.")
    return False


def _mark_sent_today():
    """Sella el envío del día para que ningún otro disparo lo duplique."""
    try:
        with open(_LAST_SENT, "w", encoding="utf-8") as f:
            f.write(_now_local().date().isoformat() + "\n")
    except Exception:
        pass


def _load_notes():
    if os.path.exists(_NOTES):
        with open(_NOTES, encoding="utf-8") as f:
            return json.load(f)
    return {}


_MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]


def _fmt_date_es(iso):
    y, m, d = (int(x) for x in iso.split("-"))
    return f"{d} {_MESES[m - 1]} {y}"


def _resolve_earnings(ticker, note, today_iso):
    """Próxima fecha de resultados: automática (Nasdaq) > notes.json; nunca una ya pasada."""
    if note.get("no_earnings"):          # p. ej. un ETF
        return note
    auto = market_data.get_next_earnings(ticker)
    if auto and auto["date"] >= today_iso:
        print(f"[resultados] {ticker}: {auto['date']} (automático)")
        note["earnings_iso"] = auto["date"]
        note["earnings_date"] = _fmt_date_es(auto["date"]) + (f" ({auto['when']})" if auto.get("when") else "")
        if auto.get("eps") is not None:
            note["estimate"] = f"BPA de consenso ~${auto['eps']:.2f}"
        return note
    iso = note.get("earnings_iso")
    if iso and iso >= today_iso:
        print(f"[resultados] {ticker}: {iso} (notes.json)")
        return note
    if iso:
        print(f"[resultados] {ticker}: la fecha de notes.json ({iso}) ya pasó; se oculta")
    for k in ("earnings_iso", "earnings_date", "estimate"):
        note.pop(k, None)
    note["earnings_date"] = "próxima fecha por confirmar"
    return note


def _save_snapshot(pos):
    """Guarda la última lectura buena de IBKR para usarla de respaldo."""
    try:
        data = {
            "_comment": "Última lectura correcta de IBKR (Flex). Se usa solo si Flex falla.",
            "captured_at": _now_local().date().isoformat(),
            "ibkr": pos,
        }
        with open(_SNAPSHOT, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
    except Exception as e:
        print(f"[ibkr] no se pudo guardar el snapshot ({e})")


def _load_ibkr(cfg):
    """Intenta IBKR Flex; si falla, usa la última lectura guardada.

    Devuelve (posiciones, aviso). `aviso` es None si los datos son en vivo;
    si no, un texto que el email muestra bien visible.
    """
    reason = "IBKR Flex no está configurado"
    if cfg.get("portfolio", {}).get("ibkr_enabled", True):
        try:
            pos = ibkr_flex.fetch_positions()
            if pos:
                _save_snapshot(pos)
                return pos, None
            reason = "IBKR Flex no devolvió posiciones"
        except Exception as e:
            msg = str(e)
            print(f"[ibkr] Flex no disponible ({msg[:200]}); usando snapshot de respaldo.")
            if "1012" in msg or "expired" in msg.lower():
                reason = ("El token de IBKR Flex venció: generá uno nuevo en IBKR y "
                          "actualizá el secret IBKR_FLEX_TOKEN en GitHub")
            else:
                reason = "IBKR Flex no respondió"
    snap = {}
    if os.path.exists(_SNAPSHOT):
        with open(_SNAPSHOT, encoding="utf-8") as f:
            snap = json.load(f)
    when = snap.get("captured_at")
    when_txt = _fmt_date_es(when) if when else "fecha desconocida"
    warning = (f"{reason}. Las cantidades y el precio medio son de la última lectura "
               f"guardada ({when_txt}); los precios de mercado sí son de hoy.")
    return snap.get("ibkr", []), warning


def main():
    if _should_skip_now():
        return
    cfg = load_config()
    overrides = cfg.get("market", {}).get("symbol_overrides", {})
    base_ccy = cfg.get("portfolio", {}).get("base_currency", "EUR")

    ibkr_pos, data_warning = _load_ibkr(cfg)
    revolut_pos = revolut.load_holdings(cfg)
    watchlist = cfg.get("portfolio", {}).get("watchlist", [])
    notes = _load_notes()

    consolidated = portfolio.consolidate(ibkr_pos, revolut_pos, watchlist)

    base = base_ccy.upper()
    sym = {"EUR": "€", "GBP": "£", "USD": "$"}.get(base, "")
    _fx_cache = {}

    def to_base(amount, ccy):
        """Convierte `amount` (en `ccy`) a la moneda base. None si no hay tasa."""
        if amount is None:
            return None
        ccy = (ccy or "USD").upper()
        if ccy not in _fx_cache:
            _fx_cache[ccy] = market_data.get_fx(ccy, base)
        r = _fx_cache[ccy]
        return amount * r if r is not None else None

    use_llm = cfg.get("insights", {}).get("use_llm")
    llm_model = cfg.get("insights", {}).get("llm_model", "claude-haiku-4-5-20251001")
    today_iso = _now_local().date().isoformat()
    today_txt = _fmt_date_es(today_iso)

    stocks = []
    for item in consolidated:
        ticker = item["ticker"]
        quote = market_data.get_quote(ticker, overrides)
        headlines = news_mod.get_news(ticker, cfg["news"].get("max_items_per_ticker", 4))
        insight = insights.build(ticker, quote, headlines, cfg)
        note = _resolve_earnings(ticker, dict(notes.get(ticker) or {}), today_iso)

        # IA: regenera resumen + corto/mediano plazo (si está activado y hay API key)
        ai = None
        if use_llm:
            ai = insights.llm_analyze(ticker, quote, headlines, note, llm_model, today=today_txt)
            if ai:
                if ai.get("summary"):
                    insight["llm_summary"] = ai["summary"]
                if ai.get("short_term"):
                    note["short_term"] = ai["short_term"]
                if ai.get("medium_term"):
                    note["medium_term"] = ai["medium_term"]

        ccy = (quote or {}).get("currency", "USD")
        last = (quote or {}).get("last")
        qty = item["quantity"]

        value_base = to_base(last * qty, ccy) if (quote and qty) else None

        # P&L vs precio medio de compra (con los lotes que tienen coste conocido)
        cost_qty = sum(l["quantity"] for l in item["lots"] if l.get("avg_price"))
        cost_native = sum(l["quantity"] * l["avg_price"] for l in item["lots"] if l.get("avg_price"))
        pos = {"quantity": qty, "sources": item["sources"], "value_base": value_base, "currency": ccy}
        if cost_qty > 0 and last:
            avg_cost = cost_native / cost_qty
            pos["avg_cost"] = round(avg_cost, 2)
            pos["pnl_pct"] = round((last / avg_cost - 1) * 100, 2)
            pos["pnl_base"] = to_base((last - avg_cost) * cost_qty, ccy)
            pos["pnl_partial"] = cost_qty < qty - 1e-6  # parte de la posición sin coste conocido

        # Plan de acción (niveles por reglas + acción/panorama de la IA si está)
        plan = insights.action_levels(quote, pos)
        if plan:
            if ai and ai.get("action"):
                plan["action"] = ai["action"]
            plan["outlook"] = (ai.get("outlook") if ai else None) or note.get("medium_term")
            plan["currency"] = ccy

        stocks.append(
            {
                "ticker": ticker,
                "name": name_for(ticker),
                "quote": dict(quote or {}, currency=ccy),
                "news": headlines,
                "insight": insight,
                "notes": note,
                "position": pos,
                "plan": plan,
            }
        )

    # Ordena por valor (desc); watchlist al final
    stocks.sort(key=lambda s: (s["position"]["quantity"] == 0, -(s["position"]["value_base"] or 0)))

    total_value = sum(s["position"]["value_base"] or 0 for s in stocks)
    totals = {
        "Patrimonio en acciones": (f"{sym}{total_value:,.0f}".replace(",", ".")) if total_value else "—",
        "Posiciones": str(sum(1 for s in stocks if s["position"]["quantity"])),
    }

    htmlout = render.render(stocks, totals, base_symbol=sym, warning=data_warning)
    out_path = cfg["delivery"].get("web_output", "docs/index.html")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(htmlout)
    print(f"[render] Dashboard escrito en {out_path}")

    if cfg["delivery"].get("email_enabled"):
        today = dt.date.today().isoformat()
        subject = f"{cfg['delivery'].get('email_subject_prefix', 'Dashboard')} — {today}"
        send_email(htmlout, subject, cfg["delivery"].get("email_to"))

    _mark_sent_today()


if __name__ == "__main__":
    main()
