# داخل _detect_rejection_confirmation:
        if long:
            wick = min(o, cl) - l
            touched = (l <= zhi * 1.008 and l >= zlo * .985)
            closed_away = cl > o and cl >= zlo * 1.001
            return touched and (wick / rng >= .22) and closed_away
        wick = h - max(o, cl)
        touched = (h >= zlo * .992 and h <= zhi * 1.015)
        closed_away = cl < o and cl <= zhi * .999
        return touched and (wick / rng >= .22) and closed_away

# داخل _evaluate_direction: اجعل شرط FVG/OB أو Sweep مرناً قليلاً في التقييم
        checks = [
            (d_bias == same, 12, 'اتجاه 1D'),
            (h4_bias == same, 18, 'اتجاه 4H'),
            (sweep, 10, 'Liquidity Sweep'),
            (bos, 15, 'BOS/MSS على 1H'),
            (disp, 10, 'Displacement'),
            (in_ote or near_ote, 15, 'منطقة OTE/فيبوناتشي'),
            (fvg_ok or ob_ok, 10, 'FVG/OB متداخل'),
            (rej_ok, 10, 'شمعة رفض + إغلاق 15M'),
        ]
