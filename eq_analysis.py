"""Расчёт суммарной АЧХ (магнитуды) и пика стека ("headroom") активного
конфига CamillaDSP по формулам RBJ Audio EQ Cookbook - тот же метод, что
раньше прогонялся вручную через одноразовые scratchpad-скрипты при каждой
правке EQ. Здесь он встроен в приложение, чтобы быть виден прямо в вебе.

Частотная характеристика каскада biquad-фильтров не зависит от порядка (это
последовательные LTI-звенья - их АЧХ в дБ складываются), поэтому для расчёта
АЧХ канала достаточно просуммировать вклад каждого фильтра из его pipeline
по списку, без учёта фактического порядка применения.
"""
import math

FS = 48000.0


def _peaking_db(f, f0, q, gain_db):
    w = 2 * math.pi * f / FS
    w0 = 2 * math.pi * f0 / FS
    A = 10 ** (gain_db / 40.0)
    alpha = math.sin(w0) / (2 * q)
    cosw0 = math.cos(w0)
    b0 = 1 + alpha * A
    b1 = -2 * cosw0
    b2 = 1 - alpha * A
    a0 = 1 + alpha / A
    a1 = -2 * cosw0
    a2 = 1 - alpha / A
    return _biquad_db(f, b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0)


def _shelf_db(f, f0, q, gain_db, high):
    w = 2 * math.pi * f / FS
    w0 = 2 * math.pi * f0 / FS
    A = 10 ** (gain_db / 40.0)
    alpha = math.sin(w0) / (2 * q)
    cosw0 = math.cos(w0)
    sqrtA = math.sqrt(A)
    sign = 1 if high else -1
    b0 = A * ((A + 1) + sign * (A - 1) * cosw0 + 2 * sqrtA * alpha)
    b1 = sign * -2 * A * ((A - 1) + sign * (A + 1) * cosw0)
    b2 = A * ((A + 1) + sign * (A - 1) * cosw0 - 2 * sqrtA * alpha)
    a0 = (A + 1) - sign * (A - 1) * cosw0 + 2 * sqrtA * alpha
    a1 = sign * 2 * ((A - 1) - sign * (A + 1) * cosw0)
    a2 = (A + 1) - sign * (A - 1) * cosw0 - 2 * sqrtA * alpha
    return _biquad_db(f, b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0)


def _pass_db(f, f0, q, high):
    w = 2 * math.pi * f / FS
    w0 = 2 * math.pi * f0 / FS
    alpha = math.sin(w0) / (2 * q)
    cosw0 = math.cos(w0)
    sign = 1 if high else -1
    b0 = (1 + sign * cosw0) / 2
    b1 = -sign * (1 + sign * cosw0)
    b2 = (1 + sign * cosw0) / 2
    a0 = 1 + alpha
    a1 = -2 * cosw0
    a2 = 1 - alpha
    return _biquad_db(f, b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0)


def _biquad_db(f, b0, b1, b2, a1, a2):
    w = 2 * math.pi * f / FS
    cosw = math.cos(w)
    sinw = math.sin(w)
    cos2w = math.cos(2 * w)
    sin2w = math.sin(2 * w)
    num_re = b0 + b1 * cosw + b2 * cos2w
    num_im = -b1 * sinw - b2 * sin2w
    den_re = 1 + a1 * cosw + a2 * cos2w
    den_im = -a1 * sinw - a2 * sin2w
    num_mag = math.hypot(num_re, num_im)
    den_mag = math.hypot(den_re, den_im)
    return 20 * math.log10(num_mag / den_mag)


def filter_db(filt, f):
    """дБ-вклад одного фильтра CamillaDSP (словарь из конфига) на частоте f."""
    ftype = filt.get('type')
    params = filt.get('parameters', {})
    if ftype == 'Biquad':
        btype = params.get('type')
        f0 = float(params.get('freq', 1000))
        q = float(params.get('q', 0.707))
        gain = float(params.get('gain', 0))
        if btype == 'Peaking':
            return _peaking_db(f, f0, q, gain)
        if btype == 'Highshelf':
            return _shelf_db(f, f0, q, gain, high=True)
        if btype == 'Lowshelf':
            return _shelf_db(f, f0, q, gain, high=False)
        if btype == 'Highpass':
            return _pass_db(f, f0, q, high=True)
        if btype == 'Lowpass':
            return _pass_db(f, f0, q, high=False)
        return 0.0
    if ftype == 'Gain':
        return float(params.get('gain', 0))
    # Delay и прочее - не влияют на магнитуду АЧХ
    return 0.0


def log_freqs(n=200, f_min=20.0, f_max=20000.0):
    ratio = (f_max / f_min) ** (1.0 / (n - 1))
    return [f_min * (ratio ** k) for k in range(n)]


def _channel_filter_names(pipeline, channel_idx):
    names = []
    for step in pipeline:
        if step.get('type') != 'Filter':
            continue
        if step.get('bypassed'):
            continue
        if channel_idx in (step.get('channels') or []):
            names.extend(step.get('names', []))
    return names


def _mixer_gain_db(config, channel_idx):
    """Суммарное усиление (в дБ) от активного (не bypassed) шага Mixer в pipeline
    для данного выходного канала - считаем источники когерентными (худший
    случай синфазного сложения), тот же подход, что использовался вручную при
    расчёте вклада моносуммирующего микшера Sub-шины."""
    pipeline = config.get('pipeline', [])
    mixers = config.get('mixers', {})
    for step in pipeline:
        if step.get('type') != 'Mixer' or step.get('bypassed'):
            continue
        mixer = mixers.get(step.get('name'))
        if not mixer:
            continue
        for mapping in mixer.get('mapping', []):
            if mapping.get('dest') != channel_idx:
                continue
            linear_sum = 0.0
            for src in mapping.get('sources', []):
                linear_sum += 10 ** (float(src.get('gain', 0)) / 20.0)
            if linear_sum <= 0:
                return None
            return 20 * math.log10(linear_sum)
    return None  # канал не является выходом ни одного активного микшера


def compute_branch_response(config, channel_idx, freqs, apply_mixer_gain=True):
    names = _channel_filter_names(config.get('pipeline', []), channel_idx)
    filters = config.get('filters', {})
    # Каналы 0/1 в этой архитектуре - вход ДО микшера (полная пред-сплитовая
    # цепочка), а не его выход, хотя тот же индекс 0/1 механически встречается
    # и в маппинге микшера to_10ch (как служебные, заглушенные -120дБ выходы
    # 1-2 физической карты) - _mixer_gain_db посчитал бы это как часть сигнала
    # фронтов, что неверно. Применяем усиление микшера только для настоящих
    # пост-микшерных ветвей (твитер/вуфер/саб).
    extra = (_mixer_gain_db(config, channel_idx) or 0.0) if apply_mixer_gain else 0.0
    out = []
    for f in freqs:
        total = extra
        for name in names:
            filt = filters.get(name)
            if filt:
                total += filter_db(filt, f)
        out.append(total)
    return out


def compute_peak(config, channel_idx, freqs, apply_mixer_gain=True):
    values = compute_branch_response(config, channel_idx, freqs, apply_mixer_gain=apply_mixer_gain)
    best_db, best_f = max(zip(values, freqs))
    return best_db, best_f


# Ветви сигнального тракта, которые показываем на графике - канал 0/1 это
# полный пред-микшерный стек (там же Headroom_Pad и весь басовый/общий EQ),
# 2/6/8 - представители ВЧ/НЧ/саба после кроссовера (Л и П почти идентичны
# после разделения, поэтому одной стороны достаточно для формы АЧХ).
BRANCHES = [
    ('front_l', 'Фронт Л (до разделения)', 0, False),
    ('front_r', 'Фронт П (до разделения)', 1, False),
    ('tweeter', 'Твитер (Л)', 2, True),
    ('woofer', 'Вуфер (Л)', 6, True),
    ('sub', 'Сабвуфер', 8, True),
]


def analyze(config, n_points=200):
    freqs = log_freqs(n_points)
    curves = {}
    for key, label, channel, apply_mixer_gain in BRANCHES:
        names = _channel_filter_names(config.get('pipeline', []), channel)
        if not names:
            continue
        curves[key] = {
            'label': label,
            'values': compute_branch_response(config, channel, freqs, apply_mixer_gain=apply_mixer_gain),
        }
    headroom = {}
    for key, channel in (('L', 0), ('R', 1)):
        if _channel_filter_names(config.get('pipeline', []), channel):
            peak_db, peak_f = compute_peak(config, channel, freqs, apply_mixer_gain=False)
            headroom[key] = {'peak_db': round(peak_db, 2), 'peak_freq': round(peak_f, 1)}
    return {'frequencies': freqs, 'curves': curves, 'headroom': headroom}
