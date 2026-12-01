    def _build_long_plan(self, entry_price, atr_w, levels, fvg_1h=None, poc_val=None):
        """Builds a strict pullback zone below or at current price, main SL, wide SL, and TPs."""
        if entry_price <= 0 or atr_w <= 0:
            return None
        max_risk_pct = 14.0
        min_risk_pct = 2.5

        # منطقة التراجع الافتراضية: أسفل السعر الحالي لمنع المطاردة
        pullback_depth = min(0.32 * atr_w, entry_price * 0.075)
        raw_low = max(0.0, entry_price - pullback_depth)
        raw_high = max(
            raw_low * 1.005,
            min(
                entry_price - min(0.06 * atr_w, entry_price * 0.015),
                entry_price * 0.994,
            ),
        )

        # إذا وُجدت فجوة سعرية صاعدة (1H FVG) قريبة وأسفل السعر الحالي، نستخدمها كمنطقة تراجع
        if fvg_1h and fvg_1h.get("found"):
            fvg_l = float(fvg_1h.get("low") or 0.0)
            fvg_h = float(fvg_1h.get("high") or 0.0)
            if 0 < fvg_l < fvg_h < entry_price * 0.998:
                raw_low = max(raw_low, fvg_l)
                raw_high = min(max(raw_high, fvg_h), entry_price * 0.996)

        # مراعاة PoC إذا كان يقع ضمن منطقة التراجع أو أسفلها
        if poc_val is not None and float(poc_val) > 0:
            poc_f = float(poc_val)
            if raw_low <= poc_f <= raw_high:
                raw_high = min(raw_high, max(raw_low * 1.004, poc_f * 1.003))

        # ضمان صارم لعدم تجاوز السعر الحالي (Anti-Chase)
        if raw_high >= entry_price:
            raw_high = entry_price * 0.992
        if raw_low >= raw_high:
            raw_low = raw_high * 0.985

        entry_low = max(0.0, raw_low)
        entry_high = max(entry_low * 1.003, raw_high)
        entry_mid = (entry_low + entry_high) / 2.0

        main_sl_cand = max(
            levels["key_support"] - 0.15 * atr_w,
            entry_mid - 1.25 * atr_w,
            entry_mid * (1.0 - max_risk_pct / 100.0),
        )
        main_sl = min(main_sl_cand, entry_low * 0.985)

        structural_wide_sl = min(levels["key_support"], levels["deep_support"]) - 0.25 * atr_w
        atr_wide_sl = entry_mid - 1.65 * atr_w
        sl_floor = entry_mid * (1.0 - max_risk_pct / 100.0)
        wide_sl = max(min(structural_wide_sl, atr_wide_sl), sl_floor)
        if wide_sl >= main_sl:
            wide_sl = min(main_sl * 0.975, entry_mid * (1.0 - min_risk_pct / 100.0))

        risk = entry_mid - main_sl
        if risk <= 0 or (risk / entry_mid * 100) > max_risk_pct:
            return None
        if (risk / entry_mid * 100) < min_risk_pct:
            main_sl = entry_mid * (1.0 - min_risk_pct / 100.0)
            risk = entry_mid - main_sl

        tp1_cand = entry_mid + 1.10 * risk
        if (
            levels["resistance_low"] > entry_mid * 1.03
            and levels["resistance_low"] < entry_mid + 1.45 * risk
        ):
            tp1 = max(tp1_cand, levels["resistance_low"])
        else:
            tp1 = tp1_cand

        tp2_cand = entry_mid + 2.00 * risk
        if (
            levels["resistance_high"] > tp1 * 1.04
            and levels["resistance_high"] < entry_mid + 2.75 * risk
        ):
            tp2 = levels["resistance_high"]
        else:
            tp2 = tp2_cand

        tp3 = max(tp2 + 0.85 * risk, entry_mid + 3.00 * risk)
        tp2_rr = abs(tp2 - entry_mid) / max(risk, 1e-12)
        if tp2_rr < MIN_TP2_RR:
            return None

        distance_risk_pct = round(abs(entry_mid - main_sl) / max(entry_mid, 1e-12) * 100.0, 4)

        zone_status = (
            "داخل منطقة التمركز"
            if entry_low <= entry_price <= entry_high
            else "السعر أعلى من منطقة التمركز (انتظر تراجعاً للمنطقة)"
        )

        return {
            "entry_low": entry_low,
            "entry_high": entry_high,
            "stop_loss": main_sl,
            "main_stop_loss": main_sl,
            "wide_stop_loss": wide_sl,
            "tp1": tp1,
            "tp2": tp2,
            "tp3": tp3,
            "risk_pct": round(risk / entry_mid * 100, 2),
            "distance_risk_pct": distance_risk_pct,
            "tp2_rr": round(tp2_rr, 2),
            "zone_status": zone_status,
        }
