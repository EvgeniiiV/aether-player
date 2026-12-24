# Aether Player - простой медиаплеер на Flask + MPV

try:
    from gevent import monkey
    monkey.patch_all(subprocess=False)
    GEVENT_AVAILABLE = True
except ImportError:
    GEVENT_AVAILABLE = False

import os
import re
import json
import time
import logging
import subprocess
import multiprocessing
import threading
from flask import Flask, render_template, request, redirect, url_for, abort, jsonify, send_from_directory

# Импорт модуля аудио-улучшений
from audio_enhancement import AudioEnhancement

# Импорт парсера CUE-файлов
from cue_parser import CueParser

try:
    from flask_socketio import SocketIO
    SOCKETIO_AVAILABLE = True
except ImportError:
    SOCKETIO_AVAILABLE = False

try:
    from camilladsp import CamillaClient
    CAMILLADSP_AVAILABLE = True
except ImportError:
    CAMILLADSP_AVAILABLE = False

from werkzeug.utils import secure_filename

from werkzeug.utils import secure_filename

import eq_analysis

# Изолированные функции для запуска процессов (сохраняем для совместимости с RPi)
def isolated_popen(command, **kwargs):
    """Запускает subprocess.Popen в отдельном процессе для изоляции от gevent"""
    import subprocess as std_subprocess
    
    def _run_popen(command, kwargs, result_queue):
        try:
            proc = std_subprocess.Popen(command, **kwargs)
            result_queue.put(proc.pid)
        except Exception as e:
            result_queue.put(f"ERROR: {str(e)}")
    
    result_queue = multiprocessing.Queue()
    process = multiprocessing.Process(target=_run_popen, args=(command, kwargs, result_queue))
    process.start()
    process.join(timeout=5)
    
    if not result_queue.empty():
        result = result_queue.get()
        if isinstance(result, str) and result.startswith("ERROR:"):
            raise Exception(result)
        return result
    return None

def isolated_run(command, **kwargs):
    """Запускает subprocess.run в отдельном процессе для изоляции от gevent"""
    import subprocess as std_subprocess
    
    def _run_subprocess(command, kwargs, result_queue):
        try:
            result = std_subprocess.run(command, **kwargs)
            output_data = {'returncode': result.returncode}
            if hasattr(result, 'stdout') and result.stdout:
                output_data['stdout'] = result.stdout
            if hasattr(result, 'stderr') and result.stderr:
                output_data['stderr'] = result.stderr
            result_queue.put(output_data)
        except Exception as e:
            result_queue.put(f"ERROR: {str(e)}")
    
    result_queue = multiprocessing.Queue()
    process = multiprocessing.Process(target=_run_subprocess, args=(command, kwargs, result_queue))
    process.start()
    process.join(timeout=5)
    
    if not result_queue.empty():
        result = result_queue.get()
        if isinstance(result, str) and result.startswith("ERROR:"):
            raise Exception(result)
        return result
    return {'returncode': -1}

# Настройка логирования (сохраняем существующую)
formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')

file_handler = logging.FileHandler('aether-player.log')
file_handler.setFormatter(formatter)

error_file_handler = logging.FileHandler('aether-player.error.log')
error_file_handler.setLevel(logging.ERROR)
error_file_handler.setFormatter(formatter)

console_handler = logging.StreamHandler()
console_handler.setFormatter(formatter)

logger = logging.getLogger('aether_player')
logger.setLevel(logging.DEBUG)
logger.addHandler(file_handler)
logger.addHandler(error_file_handler)
logger.addHandler(console_handler)
logger.propagate = False

# Конфигурация
app = Flask(__name__)

if SOCKETIO_AVAILABLE and GEVENT_AVAILABLE:
    socketio = SocketIO(app, async_mode='gevent')
elif SOCKETIO_AVAILABLE:
    socketio = SocketIO(app, async_mode='threading')
else:
    socketio = None

MEDIA_ROOT = "/mnt/hdd"
MPV_SOCKET = "/tmp/mpv_socket"
MEDIA_EXTENSIONS = ['.flac', '.wav', '.wv', '.ape', '.dsf', '.dff', '.mp3', '.aac', '.ogg', '.m4a', 
                   '.mkv', '.mp4', '.avi', '.mov', '.wmv', '.flv', '.webm', 
                   '.jpg', '.jpeg', '.png', '.bmp', '.gif', '.tiff']

def check_hdd_status():
    """Проверяет статус подключения HDD"""
    try:
        # Читаем файл статуса
        if os.path.exists('/tmp/aether-hdd-status.txt'):
            with open('/tmp/aether-hdd-status.txt', 'r') as f:
                lines = f.readlines()
                if lines and lines[0].strip() == "HDD_CONNECTED":
                    return {
                        'connected': True, 
                        'timestamp': lines[1].strip() if len(lines) > 1 else 'неизвестно',
                        'mount_point': lines[2].strip() if len(lines) > 2 else '/mnt/hdd'
                    }
                elif lines and lines[0].strip() == "HDD_NOT_CONNECTED":
                    return {
                        'connected': False,
                        'timestamp': lines[1].strip() if len(lines) > 1 else 'неизвестно',
                        'error': 'HDD не подключен или не найден'
                    }
        
        # Если файла статуса нет, проверяем напрямую
        if os.path.exists(MEDIA_ROOT) and os.path.ismount(MEDIA_ROOT):
            return {'connected': True, 'timestamp': 'проверено сейчас', 'mount_point': MEDIA_ROOT}
        else:
            return {'connected': False, 'timestamp': 'проверено сейчас', 'error': 'HDD не смонтирован'}
            
    except Exception as e:
        return {'connected': False, 'timestamp': 'ошибка проверки', 'error': str(e)}

def is_hdd_available():
    """Быстрая проверка доступности HDD"""
    return check_hdd_status()['connected']

def get_file_type(filepath):
    """Определяет тип медиафайла"""
    ext = os.path.splitext(filepath)[1].lower()
    
    audio_extensions = ['.flac', '.wav', '.wv', '.ape', '.dsf', '.dff', '.mp3', '.aac', '.ogg', '.m4a']
    video_extensions = ['.mkv', '.mp4', '.avi', '.mov', '.wmv', '.flv', '.webm']
    image_extensions = ['.jpg', '.jpeg', '.png', '.bmp', '.gif', '.tiff']
    text_extensions = ['.txt', '.log', '.nfo', '.md', '.readme', '.info', '.cue', '.m3u', '.pls']
    
    if ext in audio_extensions:
        return 'audio'
    elif ext in video_extensions:
        return 'video'
    elif ext in image_extensions:
        return 'image'
    elif ext in text_extensions:
        return 'text'
    else:
        return 'unknown'

def get_cue_info_for_folder(folder_path):
    """Получаем информацию о CUE-файлах в папке"""
    cue_albums = []
    
    if not os.path.exists(folder_path):
        return cue_albums
    
    # Ищем все CUE-файлы в папке
    cue_files = [f for f in os.listdir(folder_path) 
                 if f.lower().endswith('.cue') and os.path.isfile(os.path.join(folder_path, f))]
    
    for cue_file in cue_files:
        cue_path = os.path.join(folder_path, cue_file)
        try:
            parser = CueParser(cue_path)
            info = parser.get_info()
            
            # Проверяем, существует ли файл с музыкой
            audio_file_path = None
            if info['file']:
                test_path = os.path.join(folder_path, info['file'])
                if os.path.exists(test_path):
                    audio_file_path = test_path
            
            if audio_file_path and info['tracks']:
                cue_albums.append({
                    'cue_file': cue_file,
                    'audio_file': info['file'],
                    'audio_file_path': audio_file_path,
                    'title': info['title'] or os.path.splitext(cue_file)[0],
                    'performer': info['performer'] or 'Unknown Artist',
                    'tracks': info['tracks'],
                    'total_tracks': len(info['tracks'])
                })
                
        except Exception as e:
            print(f"Ошибка при обработке CUE-файла {cue_file}: {e}")
    
    return cue_albums

def get_best_audio_device():
    """Автоматически определяет лучшее доступное аудио устройство

    ВАЖНО: Используем alsa/default для интеграции с CamillaDSP!
    CamillaDSP настроен через ~/.asoundrc как default device.
    Звуковая цепочка: MPV -> ALSA default -> Loopback -> CamillaDSP -> Scarlett 4i4
    """
    try:
        # Проверяем доступные аудио карты для логирования
        with open('/proc/asound/cards', 'r') as f:
            cards_content = f.read()

        logger.debug(f"Доступные ALSA карты:\n{cards_content}")

        # Используем ALSA default для интеграции с CamillaDSP
        alsa_device = "alsa/default"
        logger.info(f"✅ Используем аудио устройство: {alsa_device}")
        logger.info(f"🎛️  Звук проходит через CamillaDSP (ALSA default -> Loopback -> CamillaDSP -> Scarlett)")
        logger.info(f"📊 Текущая конфигурация CamillaDSP: см. /etc/camilladsp/active-config.yml")

        return alsa_device

    except Exception as e:
        logger.error(f"Ошибка определения аудио устройства: {e}")
        logger.warning("⚠️ Используем 'auto' как fallback")
        return "auto"

def get_file_duration_ffprobe(filepath):
    """
    Получает длительность аудио файла через ffprobe как fallback для DSF/DSD файлов
    """
    try:
        import subprocess
        cmd = [
            'ffprobe', 
            '-v', 'quiet', 
            '-print_format', 'json', 
            '-show_format', 
            filepath
        ]
        
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            import json
            probe_data = json.loads(result.stdout)
            duration = float(probe_data.get('format', {}).get('duration', 0))
            if duration > 0:
                logger.info(f"📊 FFprobe определил duration: {duration:.1f}s для {os.path.basename(filepath)}")
                return duration
        else:
            logger.warning(f"FFprobe error: {result.stderr}")
    except Exception as e:
        logger.warning(f"Ошибка ffprobe для {filepath}: {e}")
    
    return None

def save_volume_setting(volume):
    """Сохраняет настройку громкости в файл"""
    try:
        volume_file = '/tmp/aether-player-volume.txt'
        with open(volume_file, 'w') as f:
            f.write(str(int(volume)))
        logger.debug(f"💾 Громкость сохранена: {volume}%")
    except Exception as e:
        logger.warning(f"Не удалось сохранить громкость: {e}")

def save_audio_enhancement_setting(preset):
    """Сохраняет настройку предустановки аудио в файл"""
    try:
        preset_file = '/tmp/aether-player-audio-enhancement.txt'
        with open(preset_file, 'w') as f:
            f.write(str(preset))
        logger.debug(f"💾 Предустановка аудио сохранена: {preset}")
    except Exception as e:
        logger.warning(f"Не удалось сохранить предустановку аудио: {e}")

def load_volume_setting():
    """Загружает сохраненную настройку громкости"""
    try:
        volume_file = '/tmp/aether-player-volume.txt'
        if os.path.exists(volume_file):
            with open(volume_file, 'r') as f:
                saved_volume = int(f.read().strip())
                # Безопасное ограничение: не более 70% при запуске
                safe_volume = min(saved_volume, 70)
                if saved_volume > 70:
                    logger.info(f"🔒 Громкость ограничена для безопасности: {saved_volume}% -> {safe_volume}%")
                else:
                    logger.info(f"📂 Загружена сохраненная громкость: {safe_volume}%")
                return safe_volume
    except Exception as e:
        logger.warning(f"Не удалось загрузить громкость: {e}")
    
    # По умолчанию - безопасные 50%
    logger.info("🔊 Установлена громкость по умолчанию: 50%")
    return 50

def load_audio_enhancement_setting():
    """Загружает сохраненную предустановку виртуальной стереосцены"""
    try:
        preset_file = '/tmp/aether-player-audio-enhancement.txt'
        if os.path.exists(preset_file):
            with open(preset_file, 'r') as f:
                saved_preset = f.read().strip()
                # Проверяем, что предустановка корректна
                if saved_preset in audio_enhancer.PRESETS:
                    logger.info(f"📂 Загружена сохраненная предустановка аудио: {saved_preset}")
                    return saved_preset
                else:
                    logger.warning(f"Некорректная сохраненная предустановка: {saved_preset}")
    except Exception as e:
        logger.warning(f"Не удалось загрузить предустановку аудио: {e}")
    
    # По умолчанию - выключено
    logger.info("🎵 Установлена предустановка аудио по умолчанию: off")
    return 'off'

def save_audio_enhancement_setting(preset):
    """Сохраняет предустановку виртуальной стереосцены в файл"""
    try:
        preset_file = '/tmp/aether-player-audio-enhancement.txt'
        with open(preset_file, 'w') as f:
            f.write(str(preset))
        logger.debug(f"💾 Предустановка аудио сохранена: {preset}")
    except Exception as e:
        logger.warning(f"Не удалось сохранить предустановку аудио: {e}")

def load_audio_enhancement_setting():
    """Загружает сохраненную предустановку виртуальной стереосцены"""
    try:
        preset_file = '/tmp/aether-player-audio-enhancement.txt'
        if os.path.exists(preset_file):
            with open(preset_file, 'r') as f:
                saved_preset = f.read().strip()
                if saved_preset in audio_enhancer.PRESETS:
                    logger.info(f"📂 Загружена сохраненная предустановка аудио: {saved_preset}")
                    return saved_preset
                else:
                    logger.warning(f"Неизвестная предустановка аудио: {saved_preset}, используем 'off'")
    except Exception as e:
        logger.warning(f"Не удалось загрузить предустановку аудио: {e}")
    
    # По умолчанию - выключено
    logger.info("🎵 Установлена предустановка аудио по умолчанию: off")
    return 'off'

# Глобальные переменные
player_process = None
last_position_update = time.time()

# Инициализация модуля аудио-улучшений
audio_enhancer = AudioEnhancement()

# Состояние плеера
player_state = {
    'status': 'stopped',
    'track': '',
    'position': 0.0,
    'duration': 0.0,
    'volume': load_volume_setting(),  # Загружаем сохраненную громкость
    'playlist': [],
    'playlist_index': -1,
    'audio_enhancement': load_audio_enhancement_setting(),  # Загружаем сохраненную предустановку
    'cue_tracks': None,  # Список треков CUE для текущего файла
    'current_cue_track': None,  # Текущий трек CUE (определяется по позиции)
    'test_tone_active': False  # Флаг: сейчас играет тестовый тон, а не обычный трек
}

# Генератор тестового тона (диагностика кроссовера CamillaDSP)
TEST_TONE_MIN_FREQUENCY = 20
TEST_TONE_MAX_FREQUENCY = 20000
TEST_TONE_DEFAULT_VOLUME = 8      # % — безопасный стартовый уровень при каждом Start
TEST_TONE_MAX_VOLUME = 60         # % — потолок регулятора, полный уровень тут не нужен
TEST_TONE_AUTOSTOP_SECONDS = 25   # автостоп, если про тон забыли посреди измерения

test_tone_state = {
    'active': False,
    'frequency': 1000.0,
    'channel': 'both',
    'volume': TEST_TONE_DEFAULT_VOLUME,
    'stop_timer': None
}

# Состояние монитора HDMI
monitor_state = {
    'display_mode': 'split',  # full, split, info
    'theme': 'dark',  # dark, light
    'current_image_index': 0,
    'image_gallery': [],  # Список изображений текущего альбома
}

# Процесс fbi для отображения изображений
fbi_process = None

def get_current_cue_track():
    """Определяет текущий трек CUE по позиции воспроизведения"""
    if not player_state.get('cue_tracks'):
        return None

    current_position = player_state['position']
    tracks = player_state['cue_tracks']
    current_file = os.path.basename(player_state.get('track', ''))

    # Для multi-file CUE нужно учитывать только треки из текущего файла
    current_file_tracks = [t for t in tracks if t.get('file') == current_file]

    if not current_file_tracks:
        # Если нет треков для текущего файла, возвращаем None
        return None

    # Находим трек, в диапазон которого попадает текущая позиция
    for i, track in enumerate(current_file_tracks):
        track_start = track.get('relative_time_seconds', 0)

        # Определяем конец трека
        if i < len(current_file_tracks) - 1:
            track_end = current_file_tracks[i + 1].get('relative_time_seconds', 0)
        else:
            # Последний трек этого файла - до конца файла
            track_end = player_state['duration']

        if track_start <= current_position < track_end:
            return track

    return None

def show_image_with_fbi(image_path):
    """Отображает изображение через fbi (framebuffer image viewer)"""
    global fbi_process

    try:
        # Останавливаем предыдущий процесс fbi если он есть
        stop_fbi()

        # Запускаем fbi для отображения изображения
        # -a: автомасштабирование
        # -noverbose: без вывода информации
        # -T 1: использовать первый терминал (tty1)
        # --nocomments: не показывать комментарии
        command = ["sudo", "fbi", "-a", "-noverbose", "-T", "1", "--nocomments", image_path]

        logger.info(f"🖼️ Запуск fbi для изображения: {image_path}")
        fbi_process = subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )
        logger.info(f"✅ FBI процесс запущен (PID: {fbi_process.pid})")
        return True

    except Exception as e:
        logger.error(f"❌ Ошибка запуска fbi: {e}")
        return False

def stop_fbi():
    """Останавливает процесс fbi"""
    global fbi_process

    try:
        # Останавливаем наш процесс
        if fbi_process and fbi_process.poll() is None:
            fbi_process.terminate()
            fbi_process.wait(timeout=2)
            logger.info("🛑 FBI процесс остановлен")

        # Дополнительно убиваем все процессы fbi через killall
        subprocess.run(["sudo", "killall", "fbi"],
                      stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL,
                      timeout=2)

        fbi_process = None

    except subprocess.TimeoutExpired:
        if fbi_process:
            fbi_process.kill()
            fbi_process = None
    except Exception as e:
        logger.error(f"Ошибка остановки fbi: {e}")

def update_position_if_playing():
    """Обновляет позицию если трек играет"""
    global player_state, last_position_update

    if player_state.get('test_tone_active'):
        # Тестовый тон не имеет "конца трека" - не даём фоновому монитору его останавливать
        return

    current_time = time.time()

    if player_state['status'] == 'playing':
        time_elapsed = current_time - last_position_update

        # Обновляем позицию на основе прошедшего времени
        if time_elapsed >= 0.1:  # Более частые обновления
            player_state['position'] += time_elapsed
            last_position_update = current_time

            # Обновляем текущий трек CUE если есть
            if player_state.get('cue_tracks'):
                player_state['current_cue_track'] = get_current_cue_track()

            # Проверяем конец трека
            if player_state['position'] >= player_state['duration'] - 0.5:
                if player_state['playlist'] and player_state['playlist_index'] < len(player_state['playlist']) - 1:
                    handle_playlist_change('next')
                else:
                    player_state['status'] = 'stopped'
                    player_state['track'] = ''
                    player_state['position'] = 0.0
                    player_state['playlist'] = []
                    player_state['playlist_index'] = -1

# Фоновый мониторинг для автопереключения треков
def background_monitor_thread():
    """Фоновый поток для мониторинга MPV и автопереключения треков независимо от браузера"""
    logger.info("🔄 Запущен фоновый мониторинг MPV для автопереключения треков")

    while True:
        try:
            # Вызываем update_position_if_playing каждые 0.5 секунды
            update_position_if_playing()
            time.sleep(0.5)
        except Exception as e:
            logger.error(f"Ошибка в фоновом мониторинге: {e}")
            time.sleep(1)  # При ошибке ждём дольше

# MPV управление
def mpv_command(command):
    """Отправляет команду в MPV через IPC сокет"""
    if not player_process or player_process.poll() is not None:
        ensure_mpv_is_running()
        if not player_process or player_process.poll() is not None:
            return {"status": "error", "message": "mpv не удалось запустить"}
    
    try:
        json_command = json.dumps(command) + '\n'
        logger.debug(f"Отправка команды MPV: {json_command.strip()}")
        
        if not os.path.exists(MPV_SOCKET):
            logger.error(f"Сокет {MPV_SOCKET} не существует")
            return {"status": "error", "message": "MPV сокет не существует"}
        
        proc_result = isolated_run(
            ['socat', '-t', '2', '-', MPV_SOCKET],
            input=json_command, text=True, check=True, capture_output=True, timeout=2.0
        )
        stdout = proc_result.get('stdout', '')
        
        if stdout:
            try:
                return json.loads(stdout)
            except json.JSONDecodeError as e:
                logger.error(f"Ошибка JSON в ответе MPV: {e}")
                return {"status": "error", "message": f"JSON error: {e}"}
        return {"status": "ok"}
    except Exception as e:
        logger.error(f"Ошибка команды MPV: {e}")
        return {"status": "error", "message": str(e)}

def get_mpv_property(prop):
    """Получает свойство из MPV"""
    response = mpv_command({"command": ["get_property", prop]})
    if response.get("status") == "error":
        return None
    return response.get("data")

def ensure_mpv_is_running():
    """Обеспечивает работу процесса MPV"""
    global player_process
    
    if not player_process or player_process.poll() is not None:
        logger.debug("Запуск MPV процесса")
        
        # Правильно завершаем старый процесс если он есть
        if player_process:
            try:
                # Очищаем зомби-процесс
                player_process.wait()
            except:
                pass
            player_process = None
        
        # Завершаем только основной MPV процесс с IPC socket, НЕ трогая MPV для изображений
        try:
            # Убиваем только процессы MPV, которые используют наш IPC socket
            isolated_run(["pkill", "-f", f"input-ipc-server={MPV_SOCKET}"], check=False)
            time.sleep(0.3)
        except:
            pass
        
        # Удаляем старый сокет
        try:
            if os.path.exists(MPV_SOCKET):
                os.remove(MPV_SOCKET)
        except:
            pass
        
        # Запускаем MPV с базовыми настройками (без --no-video для поддержки видео)
        audio_device = get_best_audio_device()
        
        # Получаем безопасную стартовую громкость
        safe_startup_volume = int(player_state['volume'] * 1.3)  # Преобразуем в MPV формат
        
        # Получаем цепочку аудиофильтров для виртуальной стереосцены
        enhancement_preset = player_state.get('audio_enhancement', 'off')
        af_string = audio_enhancer.get_mpv_af_string(enhancement_preset)
        
        # Проверяем доступность дисплея
        display_available = False
        try:
            # Проверяем переменную DISPLAY (для X11)
            if os.environ.get('DISPLAY') is not None:
                display_available = True
            else:
                # Для Raspberry Pi проверяем framebuffer
                if os.path.exists('/dev/fb0'):
                    try:
                        # Проверяем доступность framebuffer
                        result = subprocess.run(['vcgencmd', 'get_lcd_info'],
                                              capture_output=True, text=True, timeout=2)
                        display_available = "no display" not in result.stdout.lower()
                    except:
                        # Если vcgencmd недоступен, но framebuffer есть - считаем что дисплей есть
                        display_available = True
        except:
            pass

        # Выбираем видео драйвер
        # Для Raspberry Pi используем DRM для вывода видео через HDMI
        if display_available:
            if os.environ.get('DISPLAY'):
                vo_driver = "gpu"  # X11 с GPU ускорением
            else:
                vo_driver = "drm"  # DRM для прямого вывода на HDMI без X11
        else:
            vo_driver = "null"  # Headless режим без дисплея
        
        # ВАЖНО: НЕ КОММЕНТИРОВАТЬ --audio-device! 
        # Эта строка обеспечивает направление звука на правильное устройство.
        # Если звука нет - проблема в номере карты, а не в этом параметре!
        command = [
            "mpv", 
            "--idle", 
            f"--input-ipc-server={MPV_SOCKET}", 
            f"--audio-device={audio_device}",  # ⚠️ КРИТИЧЕСКИ ВАЖНО - НЕ УДАЛЯТЬ!
            f"--volume={safe_startup_volume}", # Безопасная стартовая громкость
            "--softvol-max=200",               # Максимальная программная громкость 200% для плавной регулировки
            f"--vo={vo_driver}",               # Видео вывод: gpu или null (headless)
            "--hwdec=auto-safe",               # Безопасное аппаратное декодирование (fallback на софт)
            "--vd-lavc-skiploopfilter=all",    # Пропускаем loop filter для проблемных файлов
            "--vd-lavc-fast",                  # Быстрое декодирование для совместимости
            # Аудио форматы - КРИТИЧЕСКИ ВАЖНО для Scarlett 2i2
            "--audio-format=s32",              # Принудительно используем S32 формат для Scarlett 2i2
            "--audio-channels=2",              # Стерео режим
            # DSD/DSF поддержка - КРИТИЧЕСКИ ВАЖНО для воспроизведения DSF файлов
            "--audio-samplerate=0",            # Не ресемплируем - важно для DSD!
            "--ad=+dsd_lsbf,+dsd_msbf,+dsd_lsbf_planar,+dsd_msbf_planar",  # Явно включаем DSD декодеры
            # Минимальные параметры для поддержки и аудио, и видео
        ]
        
        # Добавляем аудиофильтры если они есть
        if af_string:
            command.append(f"--af={af_string}")
            logger.info(f"🎵 Применены аудиофильтры: {af_string}")
        else:
            logger.info("🎵 Аудиофильтры отключены")
        
        logger.info(f"🖥️  Видеодрайвер: --vo={vo_driver} (дисплей {'доступен' if display_available else 'недоступен'})")
        
        # Простой запуск MPV без изоляции - исправление проблемы запуска
        try:
            import subprocess
            player_process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            logger.info(f"MPV запущен с PID {player_process.pid}")
            
            # Ждем создания сокета
            for i in range(50):  # максимум 5 секунд
                if os.path.exists(MPV_SOCKET):
                    break
                time.sleep(0.1)
            
            if not os.path.exists(MPV_SOCKET):
                logger.error("MPV запущен, но сокет не создан")
                return False
                
        except Exception as e:
            logger.error(f"Ошибка запуска MPV: {e}")
            return False
        
    return True

def apply_audio_enhancement(preset_name='off'):
    """Применяет аудиофильтры для виртуальной стереосцены"""
    global player_state, audio_enhancer
    
    try:
        # Получаем цепочку фильтров
        af_string = audio_enhancer.get_mpv_af_string(preset_name)
        
        # Обновляем состояние ВСЕГДА (даже если MPV не запущен)
        player_state['audio_enhancement'] = preset_name
        audio_enhancer.current_preset = preset_name
        
        # Сохраняем настройку
        save_audio_enhancement_setting(preset_name)
        
        # Проверяем, запущен ли MPV
        if not player_process or player_process.poll() is not None:
            logger.info(f"🎵 Предустановка '{preset_name}' сохранена (MPV не запущен, будет применена при воспроизведении)")
            return True
        
        # Если MPV запущен, пытаемся применить фильтры
        if af_string:
            # Применяем фильтры через MPV команду set_property af
            response = mpv_command({"command": ["set_property", "af", af_string]})
            logger.debug(f"MPV response for af set: {response}")
            if response and response.get("status") != "error":
                logger.info(f"🎵 Применены аудиофильтры '{preset_name}': {af_string}")
                return True
            else:
                logger.warning(f"MPV вернул ошибку при применении фильтров: {response}")
                return True
        else:
            # Очищаем фильтры - устанавливаем пустую строку
            response = mpv_command({"command": ["set_property", "af", ""]})
            logger.debug(f"MPV response for af clear: {response}")
            if response and response.get("status") != "error":
                logger.info(f"🎵 Аудиофильтры очищены (preset: {preset_name})")
                return True
            else:
                logger.warning(f"MPV вернул ошибку при очистке фильтров: {response}")
                return True
        
    except Exception as e:
        logger.error(f"Ошибка применения аудиофильтров: {e}")
        # Даже при ошибке, сохраняем настройку для следующего запуска
        try:
            player_state['audio_enhancement'] = preset_name
            audio_enhancer.current_preset = preset_name
            save_audio_enhancement_setting(preset_name)
            logger.info(f"🎵 Предустановка '{preset_name}' сохранена несмотря на ошибку")
            return True
        except:
            return False

def stop_mpv_internal():
    """Останавливает MPV процесс"""
    global player_process
    
    if player_process:
        try:
            # Сначала пытаемся нормально остановить через команду
            if player_process.poll() is None:
                mpv_command({"command": ["stop"]})
                time.sleep(0.1)
        except:
            pass
        
        try:
            # Если процесс еще живой - убиваем
            if player_process.poll() is None:
                player_process.kill()
            # ВАЖНО: всегда вызываем wait() для очистки зомби
            player_process.wait()
        except:
            pass
        
        player_process = None
    
    # Завершаем все процессы
    try:
        isolated_run(["killall", "mpv"], check=False)
        isolated_run(["sudo", "killall", "fbi"], check=False)
        time.sleep(0.1)
    except:
        pass

def emit_status_update():
    """Отправляет обновление статуса клиентам"""
    status_data = {
        'state': player_state['status'],
        'track': player_state['track'],
        'position': round(player_state['position'], 1),
        'duration': round(player_state['duration'], 1),
        'volume': player_state['volume']
    }
    if socketio:
        socketio.emit('status_update', status_data)
def status_update_task():
    """Отключённая фоновая задача"""
    pass

def handle_cue_track_change(direction):
    """Обработка смены CUE-трека внутри одного файла"""
    global player_state, last_position_update

    cue_tracks = player_state.get('cue_tracks')
    if not cue_tracks:
        return

    current_position = player_state['position']
    current_cue = player_state.get('current_cue_track')

    # Находим индекс текущего трека
    current_index = -1
    for i, track in enumerate(cue_tracks):
        if current_cue and track.get('number') == current_cue.get('number'):
            current_index = i
            break

    # Если не нашли текущий трек, определяем по позиции
    if current_index == -1:
        for i, track in enumerate(cue_tracks):
            track_start = track.get('relative_time_seconds', 0)
            if i < len(cue_tracks) - 1:
                track_end = cue_tracks[i + 1].get('relative_time_seconds', 0)
            else:
                track_end = player_state['duration']

            if track_start <= current_position < track_end:
                current_index = i
                break

    logger.info(f"[CUE NAVIGATION] Текущий индекс трека: {current_index}/{len(cue_tracks)}")

    # Определяем целевой трек
    if direction == 'next':
        if current_index < len(cue_tracks) - 1:
            target_index = current_index + 1
        else:
            logger.info("[CUE NAVIGATION] Конец альбома")
            return
    elif direction == 'previous':
        # Если воспроизведение больше 3 секунд от начала трека, перемотать в начало текущего
        if current_index >= 0:
            track_start = cue_tracks[current_index].get('relative_time_seconds', 0)
            if current_position - track_start > 3.0:
                logger.info(f"[CUE NAVIGATION] Перемотка в начало текущего трека: {track_start}s")
                mpv_command({"command": ["seek", track_start, "absolute"]})
                player_state['position'] = track_start
                player_state['current_cue_track'] = cue_tracks[current_index]
                last_position_update = time.time()
                emit_status_update()
                return

        # Иначе переход к предыдущему треку
        if current_index > 0:
            target_index = current_index - 1
        else:
            logger.info("[CUE NAVIGATION] Начало альбома")
            return
    else:
        return

    # Перематываем на начало целевого трека
    target_track = cue_tracks[target_index]
    target_time = target_track.get('relative_time_seconds', 0)

    logger.info(f"[CUE NAVIGATION] Переход на трек {target_index + 1}: {target_track.get('title')} (время: {target_time}s)")

    mpv_command({"command": ["seek", target_time, "absolute"]})
    player_state['position'] = target_time
    player_state['current_cue_track'] = target_track
    last_position_update = time.time()

    emit_status_update()

def handle_playlist_change(direction):
    """Обработка смены трека в плейлисте или CUE-треках"""
    global player_state

    # Проверяем, воспроизводим ли мы CUE-альбом
    if player_state.get('cue_tracks'):
        logger.info(f"[CUE NAVIGATION] Навигация по CUE-трекам: {direction}")
        handle_cue_track_change(direction)
        return

    if not player_state['playlist']:
        return

    current_index = player_state['playlist_index']
    
    if direction == 'next':
        if current_index < len(player_state['playlist']) - 1:
            new_index = current_index + 1
        else:
            return  # Конец плейлиста
    elif direction == 'previous':
        if player_state['position'] > 3.0 or current_index == 0:
            # Перемотка в начало текущего трека
            mpv_command({"command": ["seek", 0, "absolute"]})
            player_state['position'] = 0.0
            return
        else:
            new_index = current_index - 1
    else:
        return
    
    # Загружаем новый трек
    filepath = player_state['playlist'][new_index]
    mpv_result = mpv_command({"command": ["loadfile", filepath, "replace"]})
    
    if mpv_result.get("status") != "error":
        # Синхронизируемся с MPV для получения duration
        time.sleep(0.5)
        
        # Получаем duration с улучшенной поддержкой DSF файлов
        raw_duration = None
        is_dsf_file = filepath.lower().endswith(('.dsf', '.dff'))
        
        # Для DSF файлов используем более агрессивный подход
        retry_count = 10 if is_dsf_file else 5
        sleep_interval = 0.5 if is_dsf_file else 0.2
        
        for attempt in range(retry_count):
            raw_duration = get_mpv_property("duration")
            if raw_duration and raw_duration > 0:
                logger.info(f"🎵 MPV duration получен на попытке {attempt+1}: {raw_duration:.1f}s")
                break
            time.sleep(sleep_interval)
        
        # Fallback для DSF файлов: используем ffprobe
        if not raw_duration and is_dsf_file:
            logger.info("🔍 MPV не смог получить duration для DSF, пробуем ffprobe...")
            raw_duration = get_file_duration_ffprobe(filepath)
            if raw_duration:
                logger.info(f"✅ FFprobe успешно определил duration: {raw_duration:.1f}s")
        
        if not raw_duration:
            raw_duration = 100.0
            logger.warning(f"⚠️ Не удалось получить duration для {filepath}, используем fallback: {raw_duration}s")
        
        player_state.update({
            'status': 'playing',
            'track': os.path.basename(filepath),
            'position': 0.0,
            'duration': raw_duration,
            'playlist_index': new_index
        })
        
        # Обновляем время последнего изменения позиции
        global last_position_update
        last_position_update = time.time()
        
        logger.info(f"Переключен на трек: {player_state['track']} (duration: {raw_duration})")

# API маршруты
@app.route("/")
def index():
    return redirect(url_for('browse'))

@app.route("/audio-settings")
def audio_settings():
    """Страница настроек виртуальной стереосцены"""
    return render_template("audio_settings.html")

@app.route("/network")
def network_page():
    """Страница управления WiFi-сетями"""
    return render_template("network.html")

@app.route("/source")
def audio_source():
    """Страница выбора источника звука (HDD / Вход 1-2 / Вход 3-4)"""
    return render_template("source.html")

@app.route("/browse/")
@app.route("/browse/<path:subpath>")
def browse(subpath=""):
    # Проверяем статус HDD
    hdd_status = check_hdd_status()
    
    if not hdd_status['connected']:
        # HDD не подключен - показываем специальную страницу
        return render_template("hdd_warning.html", 
                             hdd_status=hdd_status,
                             current_subpath=subpath)
    
    current_path = os.path.join(MEDIA_ROOT, subpath)
    if not os.path.realpath(current_path).startswith(os.path.realpath(MEDIA_ROOT)):
        abort(403)
    if not os.path.isdir(current_path):
        abort(404)
    
    items = os.listdir(current_path)
    folders = sorted([i for i in items if os.path.isdir(os.path.join(current_path, i))])
    files = sorted([i for i in items if os.path.isfile(os.path.join(current_path, i))])
    parent_path = os.path.dirname(subpath) if subpath else None
    
    # Ищем CUE-файлы в текущей папке
    cue_albums = get_cue_info_for_folder(current_path)
    
    # Добавляем информацию о типах файлов
    files_with_types = []
    for file in files:
        file_path = os.path.join(current_path, file)
        file_type = get_file_type(file_path)
        files_with_types.append({
            'name': file,
            'type': file_type
        })
    
    return render_template("index.html", 
                         current_subpath=subpath, 
                         folders=folders, 
                         files_with_types=files_with_types,
                         files=files,  # Оставляем для обратной совместимости
                         cue_albums=cue_albums,  # Добавляем CUE-альбомы
                         parent_path=parent_path)

@app.route('/media/<path:filepath>')
def media_file(filepath):
    return send_from_directory(MEDIA_ROOT, filepath)

@app.route('/view_text/<path:filepath>')
def view_text(filepath):
    """Просмотр текстового файла"""
    full_path = os.path.join(MEDIA_ROOT, filepath)
    
    # Проверка безопасности пути
    if not os.path.realpath(full_path).startswith(os.path.realpath(MEDIA_ROOT)):
        abort(403)
    
    if not os.path.isfile(full_path):
        abort(404)
    
    # Проверим, что это действительно текстовый файл
    file_type = get_file_type(full_path)
    if file_type != 'text':
        abort(400, "Файл не является текстовым")
    
    try:
        # Пытаемся прочитать файл с разными кодировками
        encodings = ['utf-8', 'cp1251', 'iso-8859-1', 'ascii']
        content = None
        used_encoding = None
        
        for encoding in encodings:
            try:
                with open(full_path, 'r', encoding=encoding) as f:
                    content = f.read()
                    used_encoding = encoding
                    break
            except UnicodeDecodeError:
                continue
        
        if content is None:
            # Если не удалось прочитать как текст, попробуем как бинарный
            with open(full_path, 'rb') as f:
                raw_content = f.read()
                content = raw_content.decode('utf-8', errors='replace')
                used_encoding = 'utf-8 (с заменой ошибок)'
        
        return render_template("text_viewer.html", 
                             filepath=filepath,
                             filename=os.path.basename(filepath),
                             content=content,
                             encoding=used_encoding,
                             parent_path=os.path.dirname(filepath) if os.path.dirname(filepath) else None)
        
    except Exception as e:
        return f"Ошибка чтения файла: {str(e)}", 500

@app.route('/api/hdd-status')
def get_hdd_status():
    """API endpoint для проверки статуса HDD"""
    return jsonify(check_hdd_status())

@app.route('/api/retry-hdd-mount')
def retry_hdd_mount():
    """API endpoint для повторной попытки монтирования HDD"""
    try:
        # Запускаем скрипт монтирования
        result = subprocess.run(['/home/eu/aether-player/mount-hdd.sh'], 
                              capture_output=True, text=True, timeout=60)
        
        # Проверяем новый статус
        new_status = check_hdd_status()
        
        return jsonify({
            'success': new_status['connected'],
            'status': new_status,
            'script_output': result.stdout,
            'script_error': result.stderr
        })
        
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@app.route('/get_status')
def get_status():
    """Возвращает текущий статус плеера"""
    update_position_if_playing()

    position = player_state['position']
    duration = player_state['duration']

    # Добавляем информацию о текущем CUE треке если есть
    current_cue = player_state.get('current_cue_track')
    logger.debug(f"[GET_STATUS] status={player_state['status']}, cue_tracks={player_state.get('cue_tracks') is not None}, current_cue={current_cue is not None}")
    if current_cue:
        # Для CUE треков корректируем position и duration
        track_start = current_cue.get('relative_time_seconds', 0)

        # Определяем конец трека
        cue_tracks = player_state.get('cue_tracks', [])
        track_index = None
        for i, track in enumerate(cue_tracks):
            if track.get('number') == current_cue.get('number'):
                track_index = i
                break

        if track_index is not None:
            if track_index < len(cue_tracks) - 1:
                next_track = cue_tracks[track_index + 1]
                if next_track.get('file') == current_cue.get('file'):
                    track_end = next_track.get('relative_time_seconds', 0)
                else:
                    # Следующий трек CUE находится в другом физическом файле
                    # (multi-file CUE, как в "файл на трек" альбомах) - relative_time_seconds
                    # следующего трека тут бессмысленно (он ~0 в своём файле), текущий
                    # трек идёт до конца СВОЕГО файла
                    track_end = player_state['duration']
            else:
                track_end = player_state['duration']

            # Корректируем position и duration для отображения трека
            position = position - track_start  # Относительная позиция внутри трека
            duration = track_end - track_start  # Длительность трека

    response_data = {
        'state': player_state['status'],
        'track': player_state['track'],
        'position': round(position, 1),
        'duration': round(duration, 1),
        'volume': player_state['volume'],
        'audio_enhancement': player_state.get('audio_enhancement', 'off'),
        'start_time': player_state.get('start_time')  # Время начала для CUE треков
    }

    if current_cue:
        response_data['cue_track_title'] = current_cue.get('title', '')
        response_data['cue_track_number'] = current_cue.get('number', 0)
        response_data['cue_track_start_time'] = current_cue.get('relative_time_seconds', 0)
        response_data['cue_track_performer'] = current_cue.get('performer', '')

    logger.debug(f"[GET_STATUS] Возврат: state={response_data['state']}, pos={response_data['position']}, dur={response_data['duration']}, has_cue_data={'cue_track_number' in response_data}")

    # Запрещаем кэширование статуса
    response = jsonify(response_data)
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response

@app.route("/play", methods=['POST'])
def play():
    """Начать воспроизведение файла"""
    global player_state, monitor_state

    file_subpath = request.form.get('filepath')
    start_time = request.form.get('start_time')  # Время начала в секундах для CUE-треков
    logger.info(f"Запрос воспроизведения: {file_subpath}")
    if start_time:
        logger.info(f"Время начала: {start_time}s")

    full_path = os.path.join(MEDIA_ROOT, file_subpath)
    file_type = get_file_type(full_path)

    # Для изображений отображаем через fbi (framebuffer image viewer)
    if file_type == 'image':
        logger.info(f"Отображение изображения: {file_subpath}")

        # Обновляем состояние для галереи изображений
        image_dir = os.path.dirname(full_path)
        image_extensions = ('.jpg', '.jpeg', '.png', '.bmp', '.gif', '.tiff')
        monitor_state['image_gallery'] = [
            os.path.join(image_dir, f) for f in sorted(os.listdir(image_dir))
            if f.lower().endswith(image_extensions)
        ]
        try:
            monitor_state['current_image_index'] = monitor_state['image_gallery'].index(full_path)
        except ValueError:
            monitor_state['current_image_index'] = 0

        # Отображаем изображение через fbi
        if show_image_with_fbi(full_path):
            logger.info(f"🖼️ Изображение отображено на HDMI через fbi: {os.path.basename(full_path)} ({monitor_state['current_image_index'] + 1}/{len(monitor_state['image_gallery'])})")
            return jsonify({'status': 'ok', 'message': 'Изображение отображено'})
        else:
            logger.error(f"❌ Не удалось отобразить изображение через fbi")
            return jsonify({'status': 'error', 'message': 'Ошибка отображения изображения'})
    
    # Для аудио и видео используем MPV
    if file_type not in ['audio', 'video']:
        return jsonify({'status': 'error', 'message': 'Неподдерживаемый тип файла'})

    # Если на вкладке "Источник" выбран не HDD, CamillaDSP слушает внешний вход,
    # а не MPV - воспроизведение запустится, но звука не будет. Предупреждаем,
    # но не блокируем (пользователь может переключить источник уже после старта).
    source_warning = None
    try:
        current_source = _get_current_audio_source()
        if current_source != 'hdd':
            source_warning = (
                f"Текущий источник звука: {SOURCE_LABELS.get(current_source, current_source)}. "
                f"Воспроизведение с HDD не будет слышно, пока источник не переключён на вкладке «Источник»."
            )
    except Exception as e:
        logger.warning(f"Не удалось проверить текущий источник звука перед воспроизведением: {e}")

    # Подготавливаем MPV
    ensure_mpv_is_running()

    # НЕ закрываем изображения при воспроизведении аудио - пусть остаются на экране
    
    # Формируем плейлист только из аудио/видео файлов
    current_dir = os.path.dirname(full_path)
    logger.info(f"Полный путь: {full_path}")
    logger.info(f"Директория: {current_dir}")
    logger.info(f"Директория существует: {os.path.exists(current_dir)}")
    
    if not os.path.exists(current_dir):
        logger.error(f"Директория не найдена: {current_dir}")
        return jsonify({'status': 'error', 'message': f'Директория не найдена: {os.path.basename(current_dir)}'})
    
    all_files = os.listdir(current_dir)
    playlist = []
    
    for f in sorted(all_files):
        file_path = os.path.join(current_dir, f)
        if get_file_type(file_path) in ['audio', 'video']:
            playlist.append(file_path)
    
    try:
        playlist_index = playlist.index(full_path)
    except ValueError:
        playlist = [full_path]
        playlist_index = 0
    
    # Переключаем video output в зависимости от типа файла
    if file_type == 'video':
        # Для видео включаем DRM output для прямого вывода на HDMI
        logger.info("🎬 Видео файл - включаем DRM output для HDMI")
        # Останавливаем fbi чтобы освободить framebuffer для видео
        stop_fbi()
        mpv_command({"command": ["set_property", "vo", "drm"]})
    else:
        # Для аудио отключаем video output, чтобы не блокировать DRM для изображений
        logger.info("🎵 Аудио файл - отключаем video output (vo=null)")
        mpv_command({"command": ["set_property", "vo", "null"]})

    # Проверяем, нужно ли загружать новый файл или просто перейти к другому треку в том же файле
    current_playing_track = player_state.get('track', '')
    same_file = (file_subpath == current_playing_track and player_state.get('status') in ['playing', 'paused'])

    # Для CUE файлов с несколькими физическими файлами (A.dsf, B.dsf) нужно проверить,
    # что CUE трек принадлежит текущему физическому файлу
    if same_file and start_time and player_state.get('cue_tracks'):
        try:
            start_seconds = float(start_time)
            # Ищем CUE трек по времени начала
            target_cue_track = None
            for cue_track in player_state['cue_tracks']:
                if abs(cue_track.get('start_time_seconds', 0) - start_seconds) < 1:
                    target_cue_track = cue_track
                    break

            # Если нашли CUE трек, проверяем его физический файл
            if target_cue_track:
                cue_file = target_cue_track.get('file', '')
                current_file = os.path.basename(full_path)
                if cue_file and cue_file != current_file:
                    same_file = False  # Трек из другого файла - нужен loadfile
                    logger.info(f"🔄 CUE трек из другого физического файла: {cue_file} != {current_file}")
        except (ValueError, TypeError) as e:
            logger.warning(f"Ошибка проверки CUE трека: {e}")

    if same_file and start_time:
        # Тот же файл, но другой CUE трек - используем seek
        logger.info(f"🔄 Переключение на другой CUE трек в том же файле: {start_time}s")
        try:
            start_seconds = float(start_time)
            mpv_command({"command": ["seek", start_seconds, "absolute"]})
            # Обновляем позицию сразу
            player_state['position'] = start_seconds
            player_state['start_time'] = start_seconds
            # current_cue_track обновится автоматически в update_position_if_playing
            emit_status_update()
            resp = {'status': 'ok', 'message': 'CUE трек переключён'}
            if source_warning:
                resp['source_warning'] = source_warning
            return jsonify(resp)
        except (ValueError, TypeError) as e:
            logger.warning(f"Некорректное время начала для seek: {start_time}, ошибка: {e}")
            return jsonify({'status': 'error', 'message': 'Некорректное время начала'})

    # Новый файл - загружаем через loadfile
    mpv_result = mpv_command({"command": ["loadfile", full_path, "replace"]})
    if mpv_result.get("status") == "error":
        logger.error(f"Ошибка загрузки файла: {mpv_result}")
        return jsonify({'status': 'error', 'message': 'Ошибка загрузки файла'})
    
    # Загружаем информацию о CUE треках если есть CUE файл для этого аудио
    cue_tracks_info = None
    audio_dir = os.path.dirname(full_path)
    audio_filename = os.path.basename(full_path)

    # Обновляем галерею изображений для монитора
    image_extensions = ('.jpg', '.jpeg', '.png', '.bmp', '.gif', '.tiff')
    monitor_state['image_gallery'] = [
        os.path.join(audio_dir, f) for f in sorted(os.listdir(audio_dir))
        if f.lower().endswith(image_extensions)
    ]
    logger.info(f"🖼️ Обновлена галерея изображений: {len(monitor_state['image_gallery'])} файлов")

    for cue_file in os.listdir(audio_dir):
        if cue_file.lower().endswith('.cue'):
            cue_path = os.path.join(audio_dir, cue_file)
            try:
                parser = CueParser(cue_path)
                info = parser.get_info()
                tracks = info.get('tracks', [])

                # Для multi-file CUE проверяем, есть ли хотя бы один трек для текущего файла
                has_tracks_for_this_file = any(
                    track.get('file') == audio_filename for track in tracks
                )

                logger.debug(f"[CUE] Проверка CUE файла {cue_file}: треков={len(tracks)}, для файла {audio_filename}={has_tracks_for_this_file}")

                if has_tracks_for_this_file:
                    # Загружаем ВСЕ треки из CUE (для multi-file CUE это нужно)
                    cue_tracks_info = tracks
                    logger.info(f"📀 Загружен CUE файл: {cue_file}, всего треков: {len(cue_tracks_info)}")
                    break
                else:
                    logger.debug(f"[CUE] CUE файл {cue_file} не содержит треков для файла {audio_filename}")
            except Exception as e:
                logger.warning(f"Ошибка загрузки CUE файла {cue_file}: {e}")

    # Если указано время начала (для CUE-треков), устанавливаем позицию
    initial_position = 0.0
    if start_time:
        try:
            start_seconds = float(start_time)
            initial_position = start_seconds
            # Ждем немного, чтобы файл загрузился
            time.sleep(0.3)
            mpv_command({"command": ["seek", start_seconds, "absolute"]})
            logger.info(f"Установлена позиция: {start_seconds}s")
        except (ValueError, TypeError) as e:
            logger.warning(f"Некорректное время начала: {start_time}, ошибка: {e}")
    
    # Настройки в зависимости от типа файла
    if file_type == 'video':
        logger.info(f"Воспроизведение видео: {os.path.basename(full_path)}")
        # Включаем видео вывод и полноэкранный режим для видео
        mpv_command({"command": ["set_property", "vid", "auto"]})  # Включаем видео
        mpv_command({"command": ["set_property", "fullscreen", True]})
        mpv_command({"command": ["set_property", "vo", "gpu"]})  # GPU вывод для HDMI
    else:
        logger.info(f"Воспроизведение аудио: {os.path.basename(full_path)}")
        # Для аудио файлов отключаем видео вывод
        mpv_command({"command": ["set_property", "vid", "no"]})
    
    # СИНХРОНИЗАЦИЯ С MPV - получаем duration и volume
    time.sleep(0.5)
    
    # Получаем duration с улучшенной поддержкой DSF файлов
    raw_duration = None
    is_dsf_file = full_path.lower().endswith(('.dsf', '.dff'))
    
    # Для DSF файлов используем более агрессивный подход
    retry_count = 10 if is_dsf_file else 5
    sleep_interval = 0.5 if is_dsf_file else 0.2
    
    for attempt in range(retry_count):
        raw_duration = get_mpv_property("duration")
        if raw_duration and raw_duration > 0:
            logger.info(f"🎵 MPV duration получен на попытке {attempt+1}: {raw_duration:.1f}s")
            break
        time.sleep(sleep_interval)
    
    # Fallback для DSF файлов: используем ffprobe
    if not raw_duration and is_dsf_file:
        logger.info("🔍 MPV не смог получить duration для DSF, пробуем ffprobe...")
        raw_duration = get_file_duration_ffprobe(full_path)
        if raw_duration:
            logger.info(f"✅ FFprobe успешно определил duration: {raw_duration:.1f}s")
    
    if not raw_duration:
        raw_duration = 100.0
        logger.warning(f"⚠️ Не удалось получить duration, используем fallback: {raw_duration}s")
    
    # Получаем громкость от MPV и преобразуем обратно для пользователя
    mpv_volume = get_mpv_property("volume") or int(player_state['volume'] * 1.3)
    user_volume = int(mpv_volume / 1.3)  # Обратное преобразование
    user_volume = max(0, min(100, user_volume))  # Ограничиваем диапазон
    
    # Снимаем паузу если нужно
    pause_state = get_mpv_property("pause")
    if pause_state:
        mpv_command({"command": ["set_property", "pause", False]})
    
    # Обновляем состояние
    player_state.update({
        'status': 'playing',
        'track': file_subpath,  # Используем относительный путь для правильного сопоставления с UI
        'position': initial_position,  # Устанавливаем начальную позицию (0.0 или start_time для CUE)
        'duration': raw_duration,
        'volume': user_volume,  # Используем пользовательское значение громкости
        'playlist': playlist,
        'playlist_index': playlist_index,
        'start_time': float(start_time) if start_time else None,  # Сохраняем время начала для CUE треков
        'cue_tracks': cue_tracks_info,  # Сохраняем список треков CUE
        'current_cue_track': None  # Будет определён в update_position_if_playing
    })
    
    # Обновляем время последнего изменения позиции
    global last_position_update
    last_position_update = time.time()
    
    logger.info(f"Воспроизведение запущено: {player_state['track']}")
    emit_status_update()

    resp = {'status': 'ok'}
    if source_warning:
        resp['source_warning'] = source_warning
    return jsonify(resp)

@app.route("/toggle_pause", methods=['POST'])
def toggle_pause():
    """Переключить паузу"""
    global player_state
    
    if player_state['status'] == 'stopped':
        return jsonify({'status': 'error', 'message': 'Плеер остановлен'})
    
    if not player_process or player_process.poll() is not None:
        return jsonify({'status': 'error', 'message': 'MPV не запущен'})
    
    # Отправляем команду в MPV
    mpv_result = mpv_command({"command": ["cycle", "pause"]})
    if mpv_result.get("status") == "error":
        return jsonify({'status': 'error', 'message': 'Ошибка команды MPV'})
    
    # СИНХРОНИЗАЦИЯ С MPV - получаем реальное состояние паузы
    time.sleep(0.1)
    pause_state = get_mpv_property("pause")
    
    if pause_state is not None:
        if pause_state:
            # Переход в паузу - синхронизируем позицию с MPV
            current_position = get_mpv_property("time-pos")
            if current_position is not None and current_position >= 0:
                player_state['position'] = float(current_position)
            player_state['status'] = 'paused'
            # Обновляем текущий трек CUE если есть
            if player_state.get('cue_tracks'):
                player_state['current_cue_track'] = get_current_cue_track()
        else:
            # Снятие паузы - обновляем время последнего изменения
            global last_position_update
            last_position_update = time.time()
            player_state['status'] = 'playing'
    else:
        # Если не можем получить состояние, переключаем вручную
        if player_state['status'] == 'playing':
            player_state['status'] = 'paused'
        else:
            player_state['status'] = 'playing'
            last_position_update = time.time()
    
    logger.debug(f"Пауза переключена: {player_state['status']}")
    emit_status_update()
    
    return jsonify({'status': 'ok'})

@app.route("/stop", methods=['POST'])
def stop():
    """Остановить воспроизведение"""
    global player_state
    
    stop_mpv_internal()

    # Сначала очищаем CUE данные явно, чтобы избежать race condition
    player_state['cue_tracks'] = None
    player_state['current_cue_track'] = None
    logger.debug(f"[STOP] После очистки CUE: cue_tracks={player_state.get('cue_tracks')}, current_cue_track={player_state.get('current_cue_track')}")

    # Сбрасываем состояние
    player_state.update({
        'status': 'stopped',
        'track': '',
        'position': 0.0,
        'duration': 0.0,
        'playlist': [],
        'playlist_index': -1,
        'start_time': None
    })

    logger.info(f"[STOP] Воспроизведение остановлено. Финальное состояние: cue_tracks={player_state.get('cue_tracks')}, current_cue_track={player_state.get('current_cue_track')}")
    emit_status_update()
    
    return jsonify({'status': 'ok'})

@app.route("/seek", methods=['POST'])
def seek():
    """Перемотка на указанную позицию"""
    global player_state

    position = request.form.get('position', type=float)
    if position is None:
        return jsonify({'status': 'error', 'message': 'Позиция не указана'})

    # Для CUE треков конвертируем относительную позицию в абсолютную
    absolute_position = position
    current_cue = player_state.get('current_cue_track')
    if current_cue:
        track_start = current_cue.get('relative_time_seconds', 0)
        absolute_position = track_start + position
        logger.debug(f"CUE seek: относительная {position:.1f}s -> абсолютная {absolute_position:.1f}s")

    # Проверяем корректность позиции
    if absolute_position < 0:
        absolute_position = 0
    if absolute_position > player_state['duration']:
        absolute_position = player_state['duration']

    logger.debug(f"Перемотка на позицию: {absolute_position:.1f}")

    # Отправляем команду в MPV
    mpv_result = mpv_command({"command": ["seek", absolute_position, "absolute"]})
    if mpv_result.get("status") == "error":
        return jsonify({'status': 'error', 'message': 'Ошибка команды MPV'})

    # Устанавливаем абсолютную позицию
    player_state['position'] = absolute_position
    
    # Обновляем время последнего изменения позиции
    global last_position_update
    last_position_update = time.time()
    
    emit_status_update()
    return jsonify({'status': 'ok'})

@app.route("/playlist_change", methods=['POST'])
def playlist_change():
    """Смена трека в плейлисте"""
    direction = request.form.get('direction')
    logger.info(f"Смена трека: {direction}")
    handle_playlist_change(direction)
    return jsonify({'status': 'ok'})

@app.route("/set_volume", methods=['POST'])
def set_volume():
    """Установка громкости с использованием встроенных возможностей MPV"""
    user_volume = request.form.get('volume', 50, type=int)
    
    # Ограничиваем диапазон для безопасности
    user_volume = max(0, min(100, user_volume))
    
    # Преобразуем 0-100% пользователя в 0-200% MPV для более плавной регулировки
    # При пользовательских 0% -> MPV 0%, при 100% -> MPV 130% (комфортный максимум)
    mpv_volume = int(user_volume * 1.3)  # Простое линейное масштабирование
    
    logger.debug(f"Громкость: пользователь {user_volume}% -> MPV {mpv_volume}%")
    
    # Отправляем значение в MPV
    mpv_command({"command": ["set_property", "volume", mpv_volume]})
    
    # Сохраняем пользовательское значение
    player_state['volume'] = user_volume
    
    # Сохраняем настройку для следующего запуска
    save_volume_setting(user_volume)
    
    return jsonify({'status': 'ok', 'user_volume': user_volume, 'mpv_volume': mpv_volume})

@app.route("/view_image", methods=['POST'])
def view_image():
    """Просмотр изображения на HDMI через fbi (framebuffer image viewer)"""
    global monitor_state
    file_subpath = request.form.get('filepath')
    logger.info(f"Просмотр изображения: {file_subpath}")

    full_path = os.path.join(MEDIA_ROOT, file_subpath)
    if os.path.isfile(full_path):
        # Обновляем состояние для галереи изображений
        image_dir = os.path.dirname(full_path)
        image_extensions = ('.jpg', '.jpeg', '.png', '.bmp', '.gif', '.tiff')
        monitor_state['image_gallery'] = [
            os.path.join(image_dir, f) for f in sorted(os.listdir(image_dir))
            if f.lower().endswith(image_extensions)
        ]
        try:
            monitor_state['current_image_index'] = monitor_state['image_gallery'].index(full_path)
        except ValueError:
            monitor_state['current_image_index'] = 0

        # Отображаем изображение через fbi
        if show_image_with_fbi(full_path):
            logger.info(f"🖼️ Изображение отображено на HDMI через fbi: {os.path.basename(full_path)} ({monitor_state['current_image_index'] + 1}/{len(monitor_state['image_gallery'])})")
            return jsonify({'status': 'ok'})
        else:
            logger.error(f"❌ Не удалось отобразить изображение через fbi")
            return jsonify({'status': 'error', 'message': 'Ошибка отображения изображения'}), 500

    return jsonify({'status': 'error', 'message': 'Файл не найден'}), 404

@app.route('/upload', methods=['POST'])
def upload_file():
    """Загрузка файлов"""
    current_subpath = request.form.get('current_path', '')
    target_folder = os.path.join(MEDIA_ROOT, current_subpath)
    
    if not os.path.realpath(target_folder).startswith(os.path.realpath(MEDIA_ROOT)):
        abort(403)
    
    if 'files_to_upload' not in request.files:
        return jsonify({'status': 'error', 'message': 'No file part'}), 400
    
    files = request.files.getlist('files_to_upload')
    for file in files:
        if file and file.filename:
            filename = secure_filename(file.filename)
            save_path = os.path.join(target_folder, filename)
            file.save(save_path)
            if socketio:
                socketio.emit('file_uploaded', {'path': current_subpath, 'filename': filename})
    
    return jsonify({'status': 'success'})

@app.route('/create_folder', methods=['POST'])
def create_folder():
    """Создание папки"""
    current_subpath = request.form.get('current_path', '')
    new_folder_name = request.form.get('folder_name', '')
    
    if not new_folder_name:
        abort(400)
    
    folder_name = secure_filename(new_folder_name)
    target_folder = os.path.join(MEDIA_ROOT, current_subpath, folder_name)
    
    if not os.path.realpath(os.path.dirname(target_folder)).startswith(os.path.realpath(MEDIA_ROOT)):
        abort(403)
    
    try:
        os.makedirs(target_folder)
        if socketio:
            socketio.emit('folder_created', {'path': current_subpath, 'foldername': folder_name})
        return jsonify({'status': 'success'})
    except FileExistsError:
        return jsonify({'status': 'error', 'message': 'Папка уже существует'}), 409
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

def get_audio_status():
    """Диагностика аудиотракта: CamillaDSP, Scarlett, loopback, дубли автозапуска"""
    status = {
        'camilladsp_active': False,
        'camilladsp_config': 'неизвестно',
        'scarlett_present': False,
        'scarlett_model': None,
        'aloop_loaded': False,
        'signal_active': None,
        'extra_player_processes': 0,
        'duplicate_autostart': False,
    }
    try:
        r = subprocess.run(['systemctl', 'is-active', 'camilladsp.service'],
                            capture_output=True, text=True)
        status['camilladsp_active'] = (r.stdout.strip() == 'active')
    except Exception as e:
        logger.error(f"Ошибка проверки camilladsp: {e}")

    try:
        cfg = os.path.realpath('/etc/camilladsp/active-config.yml')
        status['camilladsp_config'] = os.path.basename(cfg)
    except Exception:
        pass

    try:
        r = subprocess.run(['aplay', '-l'], capture_output=True, text=True)
        status['scarlett_present'] = 'Scarlett' in r.stdout
        # Модель раньше была захардкожена в шаблоне ("Scarlett 4i4 USB") и
        # осталась от старой звуковой карты - определяем реальную модель из
        # вывода aplay (например "card 2: USB [Scarlett 18i20 USB], ..."),
        # а не полагаемся на название, зашитое во время другого железа.
        m = re.search(r'\[([^\]]*Scarlett[^\]]*)\]', r.stdout)
        if m:
            status['scarlett_model'] = m.group(1)
    except Exception as e:
        logger.error(f"Ошибка проверки Scarlett: {e}")

    try:
        r = subprocess.run(['lsmod'], capture_output=True, text=True)
        status['aloop_loaded'] = 'snd_aloop' in r.stdout
    except Exception as e:
        logger.error(f"Ошибка проверки snd_aloop: {e}")

    if status['camilladsp_active']:
        try:
            r = subprocess.run(
                ['journalctl', '-u', 'camilladsp', '--no-pager', '-n', '400'],
                capture_output=True, text=True)
            rms_lines = [l for l in r.stdout.split('\n') if 'signal rms' in l]
            if rms_lines:
                status['signal_active'] = 'values: [0.0, 0.0' not in rms_lines[-1]
        except Exception as e:
            logger.error(f"Ошибка проверки уровня сигнала: {e}")

    # Ожидается ровно один процесс-менеджер плеера (master+worker gunicorn под systemd).
    # Если процессов больше — значит где-то запустился ещё один экземпляр (дубль автозапуска).
    try:
        r = subprocess.run(['pgrep', '-c', '-f', 'gunicorn.*app:app'],
                            capture_output=True, text=True)
        count = int(r.stdout.strip() or 0)
        status['extra_player_processes'] = max(0, count - 2)
    except Exception as e:
        logger.error(f"Ошибка подсчёта процессов плеера: {e}")

    try:
        cron_r = subprocess.run(['crontab', '-l'], capture_output=True, text=True)
        user_unit = os.path.expanduser('~/.config/systemd/user/aether-player.service')
        status['duplicate_autostart'] = (
            'autostart-aether.sh' in cron_r.stdout or os.path.exists(user_unit)
        )
    except Exception as e:
        logger.error(f"Ошибка проверки дублей автозапуска: {e}")

    return status

def build_test_tone_lavfi_url(frequency, channel='both'):
    """Строит av://lavfi URL для синуса нужной частоты/канала (используется в MPV loadfile)"""
    frequency = max(TEST_TONE_MIN_FREQUENCY, min(TEST_TONE_MAX_FREQUENCY, float(frequency)))

    if channel == 'left':
        pan = 'pan=stereo|c0=c0|c1=0'
    elif channel == 'right':
        pan = 'pan=stereo|c0=0|c1=c0'
    else:
        pan = 'pan=stereo|c0=c0|c1=c0'

    return f"av://lavfi:sine=frequency={frequency}:sample_rate=48000,{pan}"

def _set_test_tone_mpv_volume(volume_percent):
    """Выставляет громкость MPV для тест-тона (та же формула *1.3, что и у обычного плеера)"""
    mpv_volume = int(volume_percent * 1.3)
    mpv_command({"command": ["set_property", "volume", mpv_volume]})

def cancel_test_tone_autostop():
    """Отменяет ранее запланированный автостоп тест-тона"""
    timer = test_tone_state.get('stop_timer')
    if timer:
        timer.cancel()
    test_tone_state['stop_timer'] = None

def schedule_test_tone_autostop():
    """(Пере)запускает таймер безопасности - тест-тон не должен играть без присмотра"""
    cancel_test_tone_autostop()
    timer = threading.Timer(TEST_TONE_AUTOSTOP_SECONDS, _autostop_test_tone)
    timer.daemon = True
    test_tone_state['stop_timer'] = timer
    timer.start()

def _autostop_test_tone():
    """Callback таймера: аварийно глушит тест-тон по истечении безопасного времени"""
    logger.info(f"⏱️ Автостоп тест-тона по таймауту {TEST_TONE_AUTOSTOP_SECONDS}с (защита динамика)")
    mpv_command({"command": ["stop"]})
    test_tone_state['active'] = False
    test_tone_state['stop_timer'] = None
    player_state['test_tone_active'] = False
    if player_state.get('status') == 'playing' and player_state.get('track', '').startswith('🔊 Тест-тон'):
        player_state['status'] = 'stopped'
        player_state['track'] = ''

TEST_TONE_CHANNEL_LABELS = {'both': 'оба канала', 'left': 'левый канал', 'right': 'правый канал'}

@app.route('/api/test_tone/start', methods=['POST'])
def start_test_tone():
    """Запускает генератор тестового тона через MPV (av://lavfi), минуя файловую систему.
    Сигнал идёт по штатной цепочке ALSA default -> Loopback -> CamillaDSP -> Scarlett,
    так что проверяется именно тот тракт, который слышат динамики."""
    global test_tone_state

    try:
        frequency = float(request.form.get('frequency', 1000))
    except (TypeError, ValueError):
        return jsonify({'status': 'error', 'message': 'Некорректная частота'}), 400
    frequency = max(TEST_TONE_MIN_FREQUENCY, min(TEST_TONE_MAX_FREQUENCY, frequency))

    channel = request.form.get('channel', 'both')
    if channel not in TEST_TONE_CHANNEL_LABELS:
        channel = 'both'

    # Останавливаем обычное воспроизведение, если играло, чтобы не путать состояния
    if player_state.get('status') in ('playing', 'paused') and not player_state.get('test_tone_active'):
        mpv_command({"command": ["stop"]})

    ensure_mpv_is_running()
    mpv_command({"command": ["set_property", "vid", "no"]})

    # ВАЖНО: всегда стартуем с безопасного минимального уровня, а не с последнего использованного
    volume_percent = TEST_TONE_DEFAULT_VOLUME
    _set_test_tone_mpv_volume(volume_percent)

    url = build_test_tone_lavfi_url(frequency, channel)
    mpv_result = mpv_command({"command": ["loadfile", url, "replace"]})
    if mpv_result.get("status") == "error":
        logger.error(f"Ошибка запуска тест-тона: {mpv_result}")
        return jsonify({'status': 'error', 'message': 'Не удалось запустить генератор в MPV'}), 500

    mpv_command({"command": ["set_property", "pause", False]})

    test_tone_state.update({
        'active': True,
        'frequency': frequency,
        'channel': channel,
        'volume': volume_percent,
    })

    player_state['status'] = 'playing'
    player_state['track'] = f"🔊 Тест-тон {int(frequency)} Гц ({TEST_TONE_CHANNEL_LABELS[channel]})"
    player_state['test_tone_active'] = True

    schedule_test_tone_autostop()

    logger.info(f"🎛️ Тест-тон запущен: {frequency} Гц, канал={channel}, громкость={volume_percent}% (автостоп через {TEST_TONE_AUTOSTOP_SECONDS}с)")
    return jsonify({'status': 'ok', 'frequency': frequency, 'channel': channel, 'volume': volume_percent,
                     'autostop_seconds': TEST_TONE_AUTOSTOP_SECONDS})

@app.route('/api/test_tone/update', methods=['POST'])
def update_test_tone():
    """Меняет частоту и/или канал уже играющего тест-тона, громкость НЕ трогает.
    В отличие от /start (который всегда откатывает громкость на безопасный минимум),
    это используется для живой подстройки слайдером/пресетами без прерывания измерения."""
    if not test_tone_state['active']:
        return jsonify({'status': 'error', 'message': 'Генератор не запущен'}), 400

    frequency_raw = request.form.get('frequency')
    if frequency_raw is not None:
        try:
            frequency = float(frequency_raw)
        except (TypeError, ValueError):
            return jsonify({'status': 'error', 'message': 'Некорректная частота'}), 400
        frequency = max(TEST_TONE_MIN_FREQUENCY, min(TEST_TONE_MAX_FREQUENCY, frequency))
    else:
        frequency = test_tone_state['frequency']

    channel = request.form.get('channel', test_tone_state['channel'])
    if channel not in TEST_TONE_CHANNEL_LABELS:
        channel = test_tone_state['channel']

    url = build_test_tone_lavfi_url(frequency, channel)
    mpv_result = mpv_command({"command": ["loadfile", url, "replace"]})
    if mpv_result.get("status") == "error":
        logger.error(f"Ошибка обновления тест-тона: {mpv_result}")
        return jsonify({'status': 'error', 'message': 'Не удалось обновить генератор'}), 500

    mpv_command({"command": ["set_property", "pause", False]})
    _set_test_tone_mpv_volume(test_tone_state['volume'])  # на всякий случай подтверждаем громкость

    test_tone_state['frequency'] = frequency
    test_tone_state['channel'] = channel
    player_state['track'] = f"🔊 Тест-тон {int(frequency)} Гц ({TEST_TONE_CHANNEL_LABELS[channel]})"

    schedule_test_tone_autostop()  # живая подстройка - это активность пользователя, продлеваем окно

    return jsonify({'status': 'ok', 'frequency': frequency, 'channel': channel, 'volume': test_tone_state['volume']})

@app.route('/api/test_tone/volume', methods=['POST'])
def set_test_tone_volume():
    """Меняет громкость уже играющего тест-тона и продлевает таймер автостопа"""
    if not test_tone_state['active']:
        return jsonify({'status': 'error', 'message': 'Генератор не запущен'}), 400

    try:
        volume_percent = float(request.form.get('volume', TEST_TONE_DEFAULT_VOLUME))
    except (TypeError, ValueError):
        return jsonify({'status': 'error', 'message': 'Некорректное значение громкости'}), 400

    volume_percent = max(0, min(TEST_TONE_MAX_VOLUME, volume_percent))
    _set_test_tone_mpv_volume(volume_percent)
    test_tone_state['volume'] = volume_percent

    schedule_test_tone_autostop()  # активность пользователя продлевает окно безопасности

    return jsonify({'status': 'ok', 'volume': volume_percent})

@app.route('/api/test_tone/stop', methods=['POST'])
def stop_test_tone():
    """Останавливает генератор тестового тона"""
    cancel_test_tone_autostop()
    mpv_command({"command": ["stop"]})

    test_tone_state['active'] = False
    player_state['test_tone_active'] = False
    if player_state.get('status') == 'playing' and player_state.get('track', '').startswith('🔊 Тест-тон'):
        player_state['status'] = 'stopped'
        player_state['track'] = ''

    logger.info("🛑 Тест-тон остановлен")
    return jsonify({'status': 'ok'})

@app.route('/api/test_tone/status')
def get_test_tone_status():
    """Текущее состояние генератора - для восстановления UI после обновления страницы"""
    return jsonify({
        'active': test_tone_state['active'],
        'frequency': test_tone_state['frequency'],
        'channel': test_tone_state['channel'],
        'volume': test_tone_state['volume'],
        'max_volume': TEST_TONE_MAX_VOLUME,
        'min_frequency': TEST_TONE_MIN_FREQUENCY,
        'max_frequency': TEST_TONE_MAX_FREQUENCY,
    })

def get_power_status():
    """Получает статус управления питанием периферии"""
    try:
        # Используем Python скрипт для получения статуса
        result = isolated_run(['python3', '/home/eu/aether-player/power-control.py', 'status'], check=False)
        
        if result.get('returncode') == 0:
            output = result.get('stdout', '')
            # Парсим вывод для определения состояния
            if "ВКЛЮЧЕНО" in output or "HIGH" in output:
                return "Включено"
            else:
                return "Выключено"
        else:
            return "Ошибка проверки"
    except Exception as e:
        logger.error(f"Ошибка получения статуса питания: {e}")
        return "Ошибка"

# Маршрут мониторинга системы
@app.route("/monitor")
def monitor_page():
    """Страница мониторинга системы"""
    import subprocess
    import glob
    import os
    
    # Получаем текущие параметры системы
    try:
        # Температура CPU
        temp_result = subprocess.run(['cat', '/sys/class/thermal/thermal_zone0/temp'], capture_output=True, text=True)
        temp_celsius = float(temp_result.stdout.strip()) / 1000 if temp_result.returncode == 0 else 0
        
        # Использование диска
        disk_result = subprocess.run(['df', '-h', '/'], capture_output=True, text=True)
        disk_usage = "Неизвестно"
        if disk_result.returncode == 0:
            lines = disk_result.stdout.strip().split('\n')
            if len(lines) > 1:
                disk_usage = lines[1].split()[4]  # Процент использования
        
        # Использование память
        mem_result = subprocess.run(['free', '-m'], capture_output=True, text=True)
        memory_usage = "Неизвестно"
        if mem_result.returncode == 0:
            lines = mem_result.stdout.strip().split('\n')
            if len(lines) > 1:
                mem_data = lines[1].split()
                total_mem = int(mem_data[1])
                used_mem = int(mem_data[2])
                memory_usage = f"{round(used_mem/total_mem*100, 1)}%"
        
        # Статус сервиса
        service_status = "Работает (ручной запуск)"
        try:
            service_result = subprocess.run(['systemctl', 'is-active', 'aether-player.service'], 
                                          capture_output=True, text=True)
            if service_result.returncode == 0 and service_result.stdout.strip() == 'active':
                service_status = "Работает (systemd)"
            elif service_result.returncode != 0 and service_result.stdout.strip() in ['inactive', 'failed']:
                # Сервис настроен, но неактивен - приложение запущено вручную
                service_status = "Работает (ручной запуск)"
            else:
                service_status = "Остановлен"
        except:
            pass  # Сервис не настроен, остается "Работает (ручной запуск)"
            
    except Exception as e:
        logger.error(f"Ошибка получения данных мониторинга: {e}")
        temp_celsius = 0
        disk_usage = "Ошибка"
        memory_usage = "Ошибка"
        service_status = "Ошибка"
    
    # Получаем последние отчеты
    reports = []
    try:
        # Собираем отчеты мониторинга и памяти
        report_files = []
        report_files.extend(glob.glob('/tmp/aether-monitor-*.txt'))
        report_files.extend(glob.glob('/tmp/memory-report-*.txt'))
        
        report_files.sort(key=os.path.getmtime, reverse=True)
        for report_file in report_files[:10]:  # Последние 10 отчетов
            mtime = os.path.getmtime(report_file)
            reports.append({
                'file': os.path.basename(report_file),
                'time': subprocess.run(['date', '-d', f'@{mtime}', '+%d.%m.%Y %H:%M'], 
                                     capture_output=True, text=True).stdout.strip()
            })
    except Exception as e:
        logger.error(f"Ошибка получения отчетов: {e}")
    
    monitor_data = {
        'temperature': temp_celsius,
        'disk_usage': disk_usage,
        'memory_usage': memory_usage,
        'service_status': service_status,
        'reports': reports,
        'audio': get_audio_status(),
        'test_tone_default_volume': TEST_TONE_DEFAULT_VOLUME,
        'test_tone_max_volume': TEST_TONE_MAX_VOLUME,
        'test_tone_autostop_seconds': TEST_TONE_AUTOSTOP_SECONDS,
    }

    return render_template('monitor.html', **monitor_data)

@app.route("/api/monitor")
def api_monitor():
    """API для получения данных мониторинга в JSON формате"""
    import subprocess
    import glob
    import os
    
    # Получаем текущие параметры системы (повторяем логику из monitor_page)
    try:
        # Температура CPU
        temp_result = subprocess.run(['cat', '/sys/class/thermal/thermal_zone0/temp'], capture_output=True, text=True)
        temp_celsius = float(temp_result.stdout.strip()) / 1000 if temp_result.returncode == 0 else 0
        
        # Использование диска
        disk_result = subprocess.run(['df', '-h', '/'], capture_output=True, text=True)
        disk_usage = "Неизвестно"
        if disk_result.returncode == 0:
            lines = disk_result.stdout.strip().split('\n')
            if len(lines) > 1:
                disk_usage = lines[1].split()[4]  # Процент использования
        
        # Использование память
        mem_result = subprocess.run(['free', '-m'], capture_output=True, text=True)
        memory_usage = "Неизвестно"
        if mem_result.returncode == 0:
            lines = mem_result.stdout.strip().split('\n')
            if len(lines) > 1:
                mem_data = lines[1].split()
                total_mem = int(mem_data[1])
                used_mem = int(mem_data[2])
                memory_usage = f"{round(used_mem/total_mem*100, 1)}%"
        
        # Статус сервиса
        service_status = "Работает (ручной запуск)"
        try:
            service_result = subprocess.run(['systemctl', 'is-active', 'aether-player.service'], 
                                          capture_output=True, text=True)
            if service_result.returncode == 0 and service_result.stdout.strip() == 'active':
                service_status = "Работает (systemd)"
            elif service_result.returncode != 0 and service_result.stdout.strip() in ['inactive', 'failed']:
                # Сервис настроен, но неактивен - приложение запущено вручную
                service_status = "Работает (ручной запуск)"
            else:
                service_status = "Остановлен"
        except:
            pass  # Сервис не настроен, остается "Работает (ручной запуск)"
            
    except Exception as e:
        logger.error(f"Ошибка получения данных мониторинга: {e}")
        temp_celsius = 0
        disk_usage = "Ошибка"
        memory_usage = "Ошибка"
        service_status = "Ошибка"
    
    # Получаем последние отчеты
    reports = []
    try:
        # Собираем отчеты мониторинга и памяти
        report_files = []
        report_files.extend(glob.glob('/tmp/aether-monitor-*.txt'))
        report_files.extend(glob.glob('/tmp/memory-report-*.txt'))
        
        report_files.sort(key=os.path.getmtime, reverse=True)
        for report_file in report_files[:10]:  # Последние 10 отчетов
            mtime = os.path.getmtime(report_file)
            reports.append({
                'file': os.path.basename(report_file),
                'time': subprocess.run(['date', '-d', f'@{mtime}', '+%d.%m.%Y %H:%M'], 
                                     capture_output=True, text=True).stdout.strip()
            })
    except Exception as e:
        logger.error(f"Ошибка получения отчетов: {e}")
    
    # Получаем статус питания периферии
    power_status = get_power_status()
    
    monitor_data = {
        'temperature': temp_celsius,
        'disk_usage': disk_usage,
        'memory_usage': memory_usage,
        'service_status': service_status,
        'power_status': power_status,
        'reports': reports,
        'audio': get_audio_status()
    }

    return jsonify(monitor_data)

@app.route("/monitor/report/<filename>")
def view_report(filename):
    """Просмотр конкретного отчета"""
    import os
    
    # Проверяем безопасность имени файла
    # Разрешаем файлы, которые начинаются с aether-monitor- или memory-report- и заканчиваются на .txt
    if not ((filename.startswith('aether-monitor-') or filename.startswith('memory-report-')) and 
            filename.endswith('.txt')) or '..' in filename:
        return "Недопустимое имя файла", 400
    
    report_path = f'/tmp/{filename}'
    if not os.path.exists(report_path):
        return "Отчет не найден", 404
    
    try:
        with open(report_path, 'r', encoding='utf-8') as f:
            content = f.read()
        return f"<pre style='font-family: monospace; background: #f5f5f5; padding: 20px;'>{content}</pre>"
    except Exception as e:
        return f"Ошибка чтения отчета: {e}", 500

@app.route("/api/memory-analysis", methods=['POST'])
def memory_analysis():
    """Запуск детального анализа памяти"""
    # Генерируем отчет о памяти
    logger.info("Запуск анализа памяти")
    try:
        import subprocess
        result = subprocess.run(
            ['python3', '/home/eu/aether-player/memory-monitor.py', '--save'], 
            capture_output=True, text=True, timeout=10
        )
        
        logger.info(f"Результат выполнения скрипта: returncode={result.returncode}")
        logger.info(f"stdout: {result.stdout}")
        logger.info(f"stderr: {result.stderr}")
        
        if result.returncode == 0:
            output = result.stdout.strip()
            if 'Отчет сохранен:' in output:
                filename = output.split('Отчет сохранен: ')[1].strip()
                return jsonify({
                    'status': 'success', 
                    'message': 'Отчет о памяти создан',
                    'report_path': filename
                })
            else:
                logger.warning(f"Неожиданный вывод скрипта: {output}")
                return jsonify({'status': 'error', 'error': 'Ошибка создания отчета'})
        else:
            logger.error(f"Ошибка выполнения скрипта: returncode={result.returncode}, stderr={result.stderr}")
            return jsonify({'status': 'error', 'error': f'Ошибка выполнения анализа памяти: {result.stderr}'})
    except Exception as e:
        logger.error(f"Исключение при выполнении анализа памяти: {e}")
        return jsonify({'status': 'error', 'error': f'Ошибка: {str(e)}'})

# ===== API для управления виртуальной стереосценой =====

@app.route("/api/audio-enhancement/presets", methods=['GET'])
def get_audio_enhancement_presets():
    """Получить список всех предустановок виртуальной стереосцены"""
    try:
        presets = audio_enhancer.get_all_presets()
        current_preset = player_state.get('audio_enhancement', 'off')
        
        return jsonify({
            'status': 'success',
            'presets': presets,
            'current': current_preset,
            'custom_settings': audio_enhancer.get_custom_settings()
        })
    except Exception as e:
        logger.error(f"Ошибка получения предустановок: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

@app.route("/api/audio-enhancement/apply", methods=['POST'])
def apply_audio_enhancement_api():
    """Применить предустановку виртуальной стереосцены"""
    try:
        preset_name = request.json.get('preset', 'off')
        
        if preset_name not in audio_enhancer.PRESETS:
            return jsonify({'status': 'error', 'error': 'Неизвестная предустановка'})
        
        success = apply_audio_enhancement(preset_name)
        
        if success:
            preset_info = audio_enhancer.get_preset_info(preset_name)
            # Проверяем, воспроизводится ли что-то
            is_playing = player_state.get('status') in ['playing', 'paused']
            
            if is_playing:
                message = f'Применена предустановка: {preset_info["name"]}'
            else:
                message = f'Предустановка "{preset_info["name"]}" сохранена и будет применена при воспроизведении'
            
            # Отправляем обновление всем подключенным клиентам
            if socketio:
                socketio.emit('audio_enhancement_changed', {
                    'preset': preset_name,
                    'preset_info': preset_info
                })
            
            return jsonify({
                'status': 'success',
                'message': message,
                'preset': preset_name,
                'preset_info': preset_info,
                'applied_immediately': is_playing
            })
        else:
            return jsonify({'status': 'error', 'error': 'Ошибка применения фильтров'})
            
    except Exception as e:
        logger.error(f"Ошибка применения аудио-улучшений: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

@app.route("/api/audio-enhancement/custom", methods=['POST'])
def update_custom_audio_enhancement():
    """Обновить пользовательские настройки аудио-улучшений"""
    try:
        settings = request.json.get('settings', {})
        logger.info(f"🎛️  Получены новые настройки: {settings}")
        
        updated = False
        for setting_name, value in settings.items():
            if audio_enhancer.update_custom_setting(setting_name, value):
                logger.info(f"✅ Обновлен параметр {setting_name} = {value}")
                updated = True
            else:
                logger.warning(f"❌ Не удалось обновить {setting_name} = {value}")
        
        if updated:
            # Если активна пользовательская предустановка, применяем изменения
            if player_state.get('audio_enhancement') == 'custom':
                logger.info("🔄 Применяем изменения к custom предустановке")
                apply_audio_enhancement('custom')
            
            return jsonify({
                'status': 'success',
                'message': 'Пользовательские настройки обновлены',
                'custom_settings': audio_enhancer.get_custom_settings()
            })
        else:
            return jsonify({'status': 'error', 'error': 'Не удалось обновить настройки'})
            
    except Exception as e:
        logger.error(f"Ошибка обновления пользовательских настроек: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

@app.route("/api/audio-enhancement/info/<preset_name>", methods=['GET'])
def get_audio_enhancement_info(preset_name):
    """Получить детальную информацию о предустановке"""
    try:
        if preset_name not in audio_enhancer.PRESETS:
            return jsonify({'status': 'error', 'error': 'Неизвестная предустановка'})
        
        preset_info = audio_enhancer.get_preset_info(preset_name)
        filters = audio_enhancer.get_filter_chain(preset_name)
        
        from audio_enhancement import EFFECT_EXPLANATIONS
        
        return jsonify({
            'status': 'success',
            'preset_info': preset_info,
            'filters': filters,
            'explanations': EFFECT_EXPLANATIONS
        })
        
    except Exception as e:
        logger.error(f"Ошибка получения информации о предустановке: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

@app.route("/system/shutdown", methods=['POST'])
def system_shutdown():
    """Безопасное отключение Raspberry Pi"""
    action = request.form.get('action', 'shutdown')
    
    if action == 'shutdown':
        logger.info("Запрос безопасного отключения системы")
        # Останавливаем плеер
        stop_mpv_internal()
        # Синхронизируем файловую систему
        isolated_run(['sync'], check=False)
        # Размонтируем внешний диск
        isolated_run(['sudo', 'umount', '/mnt/hdd'], check=False)
        # Запускаем немедленное отключение
        isolated_run(['sudo', 'shutdown', '-h', 'now'], check=False)
        return jsonify({'status': 'ok', 'message': 'Система отключается'})
    
    elif action == 'reboot':
        logger.info("Запрос перезагрузки системы")
        # Останавливаем плеер
        stop_mpv_internal()
        # Синхронизируем файловую систему
        isolated_run(['sync'], check=False)
        # Запускаем немедленную перезагрузку
        isolated_run(['sudo', 'shutdown', '-r', 'now'], check=False)
        return jsonify({'status': 'ok', 'message': 'Система перезагружается'})
    
    elif action == 'umount_hdd':
        logger.info("Размонтирование внешнего диска")
        # Останавливаем плеер
        stop_mpv_internal()
        # Синхронизируем данные
        isolated_run(['sync'], check=False)
        # Размонтируем диск
        result = isolated_run(['sudo', 'umount', '/mnt/hdd'], check=False)
        if result.get('returncode') == 0:
            return jsonify({'status': 'ok', 'message': 'Внешний диск безопасно отключен'})
        else:
            return jsonify({'status': 'error', 'message': 'Ошибка отключения диска'})
    
    else:
        return jsonify({'status': 'error', 'message': 'Неизвестное действие'}), 400

@app.route("/system/power", methods=['POST'])
def system_power():
    """Управление питанием периферии"""
    action = request.form.get('action', '')
    
    if action == 'on':
        logger.info("Включение питания периферии")
        result = isolated_run(['python3', '/home/eu/aether-player/power-control.py', 'on'], check=False)
        if result.get('returncode') == 0:
            return jsonify({'status': 'ok', 'message': 'Питание периферии включено'})
        else:
            return jsonify({'status': 'error', 'message': 'Ошибка включения питания'})
    
    elif action == 'off':
        logger.info("Выключение питания периферии")
        result = isolated_run(['python3', '/home/eu/aether-player/power-control.py', 'safe-off'], check=False)
        if result.get('returncode') == 0:
            return jsonify({'status': 'ok', 'message': 'Питание периферии безопасно выключено'})
        else:
            return jsonify({'status': 'error', 'message': 'Ошибка выключения питания'})
    
    elif action == 'status':
        power_status = get_power_status()
        return jsonify({'status': 'ok', 'power_status': power_status})
    
    else:
        return jsonify({'status': 'error', 'message': 'Неизвестное действие'}), 400

@app.route("/system/cancel-shutdown", methods=['POST'])
def cancel_shutdown():
    """Отмена запланированного отключения"""
    logger.info("Отмена запланированного отключения")
    isolated_run(['sudo', 'shutdown', '-c'], check=False)
    return jsonify({'status': 'ok', 'message': 'Отключение отменено'})

# WebSocket обработчики
if socketio:
    @socketio.on('connect')
    def handle_connect():
        logger.info('Клиент подключился')
        emit_status_update()

# Запуск фонового мониторинга при импорте модуля
# (это нужно для работы с systemd, который не выполняет блок if __name__)
monitor_thread = threading.Thread(target=background_monitor_thread, daemon=True)
monitor_thread.start()
logger.info("🔄 Запущен фоновый мониторинг MPV")

# ============================================================================
# HDMI MONITOR ENDPOINTS
# ============================================================================

def get_audio_metadata(file_path):
    """Получить метаданные аудиофайла через ffprobe"""
    try:
        cmd = [
            'ffprobe', '-v', 'quiet', '-print_format', 'json',
            '-show_format', '-show_streams', file_path
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if result.returncode == 0:
            data = json.loads(result.stdout)

            # Ищем аудио стрим
            audio_stream = None
            for stream in data.get('streams', []):
                if stream.get('codec_type') == 'audio':
                    audio_stream = stream
                    break

            if audio_stream:
                sample_rate = audio_stream.get('sample_rate', 'N/A')
                channels = audio_stream.get('channels', 'N/A')
                codec = audio_stream.get('codec_name', 'N/A').upper()

                # Битрейт из format или stream
                bitrate = data.get('format', {}).get('bit_rate')
                if not bitrate:
                    bitrate = audio_stream.get('bit_rate')

                if bitrate:
                    bitrate_kbps = int(bitrate) // 1000
                    bitrate_str = f"{bitrate_kbps} kbps"
                else:
                    bitrate_str = "N/A"

                return {
                    'format': codec,
                    'sample_rate': f"{int(sample_rate) // 1000} kHz" if sample_rate != 'N/A' else 'N/A',
                    'channels': f"{channels} ch" if channels != 'N/A' else 'N/A',
                    'bitrate': bitrate_str
                }
    except Exception as e:
        logger.error(f"Ошибка получения метаданных: {e}")

    return {
        'format': 'N/A',
        'sample_rate': 'N/A',
        'channels': 'N/A',
        'bitrate': 'N/A'
    }

@app.route("/hdmi-display")
def hdmi_display():
    """Страница HDMI монитора"""
    return render_template("monitor_display.html")

@app.route("/api/hdmi-display/state")
def get_hdmi_display_state():
    """Получить состояние монитора и плеера"""
    global monitor_state, player_state

    # Получаем метаданные текущего трека
    metadata = {'format': '-', 'sample_rate': '-', 'channels': '-', 'bitrate': '-'}
    if player_state['track'] and player_state['status'] != 'stopped':
        track_path = os.path.join(MEDIA_ROOT, player_state['track'])
        if os.path.exists(track_path):
            metadata = get_audio_metadata(track_path)

    # Собираем полную информацию
    cue_tracks = player_state.get('cue_tracks')
    current_cue_track = player_state.get('current_cue_track')

    logger.debug(f"[HDMI_DISPLAY_STATE] cue_tracks={cue_tracks is not None}, current_cue={current_cue_track is not None}")

    response = {
        'monitor': monitor_state,
        'player': {
            'status': player_state['status'],
            'track': player_state['track'],
            'position': player_state['position'],
            'duration': player_state['duration'],
            'volume': player_state['volume'],
            'playlist': player_state['playlist'],
            'playlist_index': player_state['playlist_index'],
            'cue_tracks': cue_tracks,
            'current_cue_track': current_cue_track,
            'metadata': metadata
        }
    }

    return jsonify(response)

@app.route("/api/hdmi-display/set_mode", methods=['POST'])
def set_hdmi_display_mode():
    """Установить режим отображения HDMI монитора"""
    global monitor_state
    data = request.get_json()
    mode = data.get('mode')

    if mode in ['full', 'split', 'info']:
        monitor_state['display_mode'] = mode
        logger.info(f"🖥️ Режим HDMI монитора изменен на: {mode}")
        return jsonify({'status': 'ok', 'mode': mode})

    return jsonify({'status': 'error', 'message': 'Invalid mode'}), 400

@app.route("/api/hdmi-display/set_theme", methods=['POST'])
def set_hdmi_display_theme():
    """Установить тему HDMI монитора"""
    global monitor_state
    data = request.get_json()
    theme = data.get('theme')

    if theme in ['dark', 'light']:
        monitor_state['theme'] = theme
        logger.info(f"🎨 Тема HDMI монитора изменена на: {theme}")
        return jsonify({'status': 'ok', 'theme': theme})

    return jsonify({'status': 'error', 'message': 'Invalid theme'}), 400

@app.route("/api/hdmi-display/navigate_image", methods=['POST'])
def navigate_hdmi_display_image():
    """Навигация по галерее изображений"""
    global monitor_state
    data = request.get_json()
    direction = data.get('direction')  # 'next' or 'prev'

    gallery = monitor_state['image_gallery']
    if not gallery:
        return jsonify({'status': 'error', 'message': 'No images in gallery'}), 400

    current_index = monitor_state['current_image_index']

    if direction == 'next':
        monitor_state['current_image_index'] = (current_index + 1) % len(gallery)
    elif direction == 'prev':
        monitor_state['current_image_index'] = (current_index - 1) % len(gallery)
    else:
        return jsonify({'status': 'error', 'message': 'Invalid direction'}), 400

    new_image = gallery[monitor_state['current_image_index']]
    logger.info(f"🖼️ Переключение изображения: {direction} -> {new_image}")

    # Отображаем новое изображение через fbi
    if show_image_with_fbi(new_image):
        return jsonify({
            'status': 'ok',
            'index': monitor_state['current_image_index'],
            'image': new_image,
            'total': len(gallery)
        })
    else:
        return jsonify({'status': 'error', 'message': 'Failed to display image'}), 500

# ===== API для переключения источника звука (HDD / Вход 1-2 / Вход 3-4) =====

SOURCE_LABELS = {'hdd': 'HDD', 'in12': 'Вход 1-2', 'in34': 'Вход 3-4', 'bluetooth': 'Bluetooth'}

def _get_current_audio_source():
    """Текущий активный источник звука ('hdd'/'in12'/'in34'/'bluetooth'), который слушает CamillaDSP.
    При ошибке опроса возвращает 'hdd' (значение по умолчанию), чтобы не блокировать воспроизведение."""
    result = subprocess.run(['/usr/local/bin/audio-input', '--json', 'status'],
                             capture_output=True, text=True, timeout=10)
    data = json.loads(result.stdout)
    return data.get('source', 'hdd')

@app.route("/api/source/status", methods=['GET'])
def get_audio_source_status():
    """Текущий активный источник звука, который слушает CamillaDSP"""
    try:
        return jsonify({'status': 'success', 'source': _get_current_audio_source()})
    except Exception as e:
        logger.error(f"Ошибка получения статуса источника звука: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

@app.route("/api/source/select", methods=['POST'])
def select_audio_source():
    """Переключить источник звука: hdd / in12 (вход 1-2) / in34 (вход 3-4) / bluetooth"""
    source = request.json.get('source', 'hdd')
    if source not in ('hdd', 'in12', 'in34', 'bluetooth'):
        return jsonify({'status': 'error', 'error': f'Неизвестный источник: {source}'})
    try:
        result = subprocess.run(['/usr/local/bin/audio-input', source],
                                 capture_output=True, text=True, timeout=15)
        if result.returncode == 0:
            logger.info(f"Источник звука переключен на: {source}")
            return jsonify({'status': 'success', 'source': source, 'message': result.stdout})
        else:
            logger.error(f"Ошибка переключения источника звука: {result.stderr}")
            return jsonify({'status': 'error', 'error': result.stderr or result.stdout})
    except Exception as e:
        logger.error(f"Исключение при переключении источника звука: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

# ===== API для временного окна сопряжения Bluetooth (2026-12-23) =====
# Модель безопасности: вместо постоянной discoverable/pairable (любое устройство
# в радиусе могло бы сопрячься без подтверждения - см. bt-agent.service,
# NoInputNoOutput/Just Works) сопряжение новых устройств теперь разрешается
# только на ограниченное время, включаемое отсюда. Сам веб-интерфейс
# aether-player доступен только из локальной сети (порт 8080 ограничен
# файрволом до LAN/localhost - см. /etc/iptables/rules.v4 и rules.v6), поэтому
# включить окно сопряжения может только тот, кто уже в сети Anna. Уже
# сопряжённые устройства (телефон) продолжают переподключаться в обычном
# режиме, когда окно закрыто - discoverable/pairable нужны только для НОВОГО
# сопряжения.

BLUETOOTH_PAIRING_WINDOW_SEC = 180

bluetooth_pairing_lock = threading.Lock()
bluetooth_pairing_state = {'enabled': False, 'enabled_at': None}

def _bluetoothctl(*args):
    return subprocess.run(['bluetoothctl', *args], capture_output=True, text=True, timeout=10)

def _bluetooth_pairing_timeout_worker(generation):
    time.sleep(BLUETOOTH_PAIRING_WINDOW_SEC)
    with bluetooth_pairing_lock:
        # Если за время ожидания окно уже продлили повторным нажатием
        # (новое generation) - эта, более старая, попытка выключения не нужна.
        if bluetooth_pairing_state.get('generation') != generation:
            return
        _bluetoothctl('discoverable', 'off')
        _bluetoothctl('pairable', 'off')
        bluetooth_pairing_state['enabled'] = False
        bluetooth_pairing_state['enabled_at'] = None
        logger.info("Окно сопряжения Bluetooth закрыто (истекло время)")

@app.route("/api/bluetooth/pairing/status", methods=['GET'])
def get_bluetooth_pairing_status():
    with bluetooth_pairing_lock:
        enabled = bluetooth_pairing_state['enabled']
        enabled_at = bluetooth_pairing_state['enabled_at']
    remaining = 0
    if enabled and enabled_at is not None:
        remaining = max(0, int(BLUETOOTH_PAIRING_WINDOW_SEC - (time.time() - enabled_at)))
    return jsonify({'status': 'success', 'enabled': enabled, 'remaining_seconds': remaining})

@app.route("/api/bluetooth/pairing/enable", methods=['POST'])
def enable_bluetooth_pairing():
    """Открыть окно сопряжения новых Bluetooth-устройств на BLUETOOTH_PAIRING_WINDOW_SEC
    секунд. Повторный вызов просто продлевает окно заново."""
    try:
        r1 = _bluetoothctl('discoverable', 'on')
        r2 = _bluetoothctl('pairable', 'on')
        if r1.returncode != 0 or r2.returncode != 0:
            return jsonify({'status': 'error', 'error': (r1.stderr or r1.stdout or '') + (r2.stderr or r2.stdout or '')})

        with bluetooth_pairing_lock:
            generation = bluetooth_pairing_state.get('generation', 0) + 1
            bluetooth_pairing_state['generation'] = generation
            bluetooth_pairing_state['enabled'] = True
            bluetooth_pairing_state['enabled_at'] = time.time()

        threading.Thread(target=_bluetooth_pairing_timeout_worker, args=(generation,), daemon=True).start()
        logger.info(f"Окно сопряжения Bluetooth открыто на {BLUETOOTH_PAIRING_WINDOW_SEC}с")
        return jsonify({'status': 'success', 'remaining_seconds': BLUETOOTH_PAIRING_WINDOW_SEC})
    except Exception as e:
        logger.error(f"Ошибка открытия окна сопряжения Bluetooth: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

@app.route("/api/bluetooth/pairing/disable", methods=['POST'])
def disable_bluetooth_pairing():
    """Закрыть окно сопряжения раньше срока."""
    try:
        _bluetoothctl('discoverable', 'off')
        _bluetoothctl('pairable', 'off')
        with bluetooth_pairing_lock:
            bluetooth_pairing_state['generation'] = bluetooth_pairing_state.get('generation', 0) + 1
            bluetooth_pairing_state['enabled'] = False
            bluetooth_pairing_state['enabled_at'] = None
        logger.info("Окно сопряжения Bluetooth закрыто вручную")
        return jsonify({'status': 'success'})
    except Exception as e:
        logger.error(f"Ошибка закрытия окна сопряжения Bluetooth: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

# ===== API для громкости Bluetooth-источника (2026-12-25) =====
# AVRCP absolute volume у этого телефона (и похоже, у связки BlueZ/bluealsa
# в принципе) не доходит до Pi вообще - проверено напрямую мониторингом D-Bus
# (busctl --system monitor org.bluealsa): 0 событий изменения громкости при
# свайпе слайдера телефона от края до края, т.е. громкость с телефона
# использовать нельзя. Вместо этого громкость регулируется отсюда, через
# виртуальный микшер-контрол ALSA "BluetoothVolume" (softvol, см.
# pcm.camilladsp_bt в /etc/asound.conf) - значение сохраняется на диск и
# применяется заново при каждом запуске Bluetooth-моста (см. audio-input).

BLUETOOTH_VOLUME_FILE = "/var/lib/aether-player/bt-volume.txt"
BLUETOOTH_VOLUME_DEFAULT = 35

def _get_bluetooth_volume():
    try:
        with open(BLUETOOTH_VOLUME_FILE) as f:
            return max(0, min(100, int(f.read().strip())))
    except Exception:
        return BLUETOOTH_VOLUME_DEFAULT

@app.route("/api/bluetooth/volume", methods=['GET'])
def get_bluetooth_volume():
    return jsonify({'status': 'success', 'volume': _get_bluetooth_volume()})

@app.route("/api/bluetooth/volume", methods=['POST'])
def set_bluetooth_volume():
    """Установить громкость Bluetooth-источника (0-100), независимо от
    громкости на самом телефоне (она не работает, см. комментарий выше)."""
    try:
        body = request.get_json(silent=True) or {}
        if 'volume' not in body:
            return jsonify({'status': 'error', 'error': 'Не передан параметр volume'})
        volume = max(0, min(100, int(body['volume'])))

        r = subprocess.run(['amixer', '-D', 'hw:Loopback', 'sset', 'BluetoothVolume', f'{volume}%'],
                            capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return jsonify({'status': 'error', 'error': r.stderr or r.stdout})

        with open(BLUETOOTH_VOLUME_FILE, 'w') as f:
            f.write(str(volume))

        return jsonify({'status': 'success', 'volume': volume})
    except Exception as e:
        logger.error(f"Ошибка установки громкости Bluetooth: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

# ===== API для кнопки MONO (проверка симметрии усиления/колонок на слух) =====

MONO_SUM_STEP_NAME = "mono_sum"

def _camilladsp_client():
    """Короткое подключение к WebSocket CamillaDSP для одной операции"""
    c = CamillaClient('127.0.0.1', 1234)
    c.connect()
    return c

def _find_mono_sum_index(pipeline):
    """Находит индекс шага mono_sum в pipeline активного конфига CamillaDSP"""
    for i, step in enumerate(pipeline):
        if step.get('type') == 'Mixer' and step.get('name') == MONO_SUM_STEP_NAME:
            return i
    return None

@app.route("/api/mono/status", methods=['GET'])
def get_mono_status():
    """Текущее состояние режима MONO (включено = шаг mono_sum не bypassed)"""
    if not CAMILLADSP_AVAILABLE:
        return jsonify({'status': 'error', 'error': 'camilladsp library не установлена'})
    try:
        c = _camilladsp_client()
        cfg = c.config.active()
        idx = _find_mono_sum_index(cfg.get('pipeline', []))
        if idx is None:
            return jsonify({'status': 'error', 'error': 'Шаг mono_sum не найден в активном конфиге CamillaDSP'})
        bypassed = cfg['pipeline'][idx].get('bypassed')
        return jsonify({'status': 'success', 'mono': not bypassed})
    except Exception as e:
        logger.error(f"Ошибка получения статуса MONO: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

@app.route("/api/mono/toggle", methods=['POST'])
def toggle_mono():
    """Включить/выключить суммирование L+R в моно (живой bypass, без перезагрузки конфига)"""
    if not CAMILLADSP_AVAILABLE:
        return jsonify({'status': 'error', 'error': 'camilladsp library не установлена'})
    try:
        c = _camilladsp_client()
        cfg = c.config.active()
        idx = _find_mono_sum_index(cfg.get('pipeline', []))
        if idx is None:
            return jsonify({'status': 'error', 'error': 'Шаг mono_sum не найден в активном конфиге CamillaDSP'})

        body = request.get_json(silent=True) or {}
        if 'enable' in body:
            enable = bool(body['enable'])
        else:
            # Без явного enable - просто переключаем текущее состояние
            currently_bypassed = cfg['pipeline'][idx].get('bypassed')
            enable = bool(currently_bypassed)

        c.config.set_value(f'/pipeline/{idx}/bypassed', not enable)
        logger.info(f"MONO режим: {'включен' if enable else 'выключен'}")
        return jsonify({'status': 'success', 'mono': enable})
    except Exception as e:
        logger.error(f"Ошибка переключения MONO: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

# ===== API для фазы/задержки сабвуферов (сведение с основными колонками) =====
# Независимые Л/П (2026-11-08): сабы стоят на разном расстоянии от
# слушателя и выровнять физически нельзя, поэтому у каждого свой фильтр.

SUB_PHASE_FILTER_NAMES = {'l': 'Sub_Phase_L', 'r': 'Sub_Phase_R'}
SUB_DELAY_FILTER_NAMES = {'l': 'Sub_Delay_L', 'r': 'Sub_Delay_R'}
SUB_DELAY_MAX_MS = 20.0

def _sub_side_from_request(body):
    """Извлекает и валидирует сторону саба ('l'/'r') из тела запроса."""
    side = str(body.get('side', '')).lower()
    if side not in ('l', 'r'):
        raise ValueError("Параметр 'side' должен быть 'l' или 'r'")
    return side

# Фаза/задержка каждого саба общие для всех пресетов (одни и те же физические
# сабвуферы и комната, независимо от того, какие колонки сейчас играют) - при
# живом изменении значение пишется live через WebSocket (для немедленного
# эффекта) и дополнительно на диск, во ВСЕ пресеты сразу, чтобы выбор
# переживал перезапуск CamillaDSP/перезагрузку Pi, но менять его можно в
# любой момент через веб-интерфейс.
CAMILLADSP_CONFIG_DIR = "/etc/camilladsp/configs"
CAMILLADSP_PRESET_FILES = [
    os.path.join(CAMILLADSP_CONFIG_DIR, "fullrange-stereo.yml"),
    os.path.join(CAMILLADSP_CONFIG_DIR, "coral12-tx50-eq.yml"),
    os.path.join(CAMILLADSP_CONFIG_DIR, "altec601b-biamp-3000hz-flat.yml"),
]

def _patch_yaml_scalar(file_path, filter_name, param_name, new_value_literal):
    """Точечно меняет один скалярный параметр (например 'inverted' внутри
    parameters фильтра Sub_Phase) в YAML-конфиге CamillaDSP на диске, не
    трогая остальные строки и комментарии - в отличие от полного
    yaml.safe_load()+dump(), который уничтожил бы все комментарии в файле."""
    with open(file_path, 'r', encoding='utf-8') as fh:
        lines = fh.readlines()

    def indent_of(line):
        return len(line) - len(line.lstrip(' '))

    filter_line_idx = None
    filter_indent = None
    for i, line in enumerate(lines):
        if line.strip() == f"{filter_name}:":
            filter_line_idx = i
            filter_indent = indent_of(line)
            break
    if filter_line_idx is None:
        raise ValueError(f"Фильтр {filter_name} не найден в {file_path}")

    block_end = len(lines)
    for j in range(filter_line_idx + 1, len(lines)):
        line = lines[j]
        if line.strip() == '':
            continue
        if indent_of(line) <= filter_indent:
            block_end = j
            break

    param_idx = None
    for j in range(filter_line_idx + 1, block_end):
        if line_strip := lines[j].strip():
            if line_strip.startswith(f"{param_name}:"):
                param_idx = j
                break
    if param_idx is None:
        raise ValueError(f"Параметр {param_name} не найден в блоке {filter_name} ({file_path})")

    leading_ws = lines[param_idx][:indent_of(lines[param_idx])]
    lines[param_idx] = f"{leading_ws}{param_name}: {new_value_literal}\n"

    with open(file_path, 'w', encoding='utf-8') as fh:
        fh.writelines(lines)

def _persist_sub_param_to_disk(filter_name, param_name, new_value_literal):
    """Сохраняет параметр фильтра сабвуфера во все пресеты на диске.
    Возвращает список ошибок (пустой список = везде успешно)."""
    errors = []
    for path in CAMILLADSP_PRESET_FILES:
        try:
            _patch_yaml_scalar(path, filter_name, param_name, new_value_literal)
        except Exception as e:
            errors.append(f"{os.path.basename(path)}: {e}")
    if errors:
        logger.error(f"Не удалось сохранить {filter_name}.{param_name} на диск: {'; '.join(errors)}")
    return errors

@app.route("/api/sub/status", methods=['GET'])
def get_sub_status():
    """Текущие фаза (инверсия) и задержка обоих сабвуферов (Л/П) в активном конфиге CamillaDSP"""
    if not CAMILLADSP_AVAILABLE:
        return jsonify({'status': 'error', 'error': 'camilladsp library не установлена'})
    try:
        c = _camilladsp_client()
        cfg = c.config.active()
        filters = cfg.get('filters', {})
        result = {'status': 'success', 'max_delay_ms': SUB_DELAY_MAX_MS}
        for side in ('l', 'r'):
            phase_filter = filters.get(SUB_PHASE_FILTER_NAMES[side])
            delay_filter = filters.get(SUB_DELAY_FILTER_NAMES[side])
            if phase_filter is None or delay_filter is None:
                return jsonify({'status': 'error', 'error': f"Фильтры {SUB_PHASE_FILTER_NAMES[side]}/{SUB_DELAY_FILTER_NAMES[side]} не найдены в активном конфиге CamillaDSP"})
            result[side] = {
                'inverted': bool(phase_filter['parameters'].get('inverted')),
                'delay_ms': float(delay_filter['parameters'].get('delay', 0)),
            }
        return jsonify(result)
    except Exception as e:
        logger.error(f"Ошибка получения статуса фазы/задержки сабвуферов: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

@app.route("/api/sub/phase", methods=['POST'])
def set_sub_phase():
    """Переключить полярность одного из сабвуферов (0°/180°) по 'side' ('l'/'r'), живое изменение без перезагрузки конфига"""
    if not CAMILLADSP_AVAILABLE:
        return jsonify({'status': 'error', 'error': 'camilladsp library не установлена'})
    try:
        body = request.get_json(silent=True) or {}
        side = _sub_side_from_request(body)
        filter_name = SUB_PHASE_FILTER_NAMES[side]

        c = _camilladsp_client()
        cfg = c.config.active()
        phase_filter = cfg.get('filters', {}).get(filter_name)
        if phase_filter is None:
            return jsonify({'status': 'error', 'error': f'Фильтр {filter_name} не найден в активном конфиге CamillaDSP'})

        if 'inverted' in body:
            inverted = bool(body['inverted'])
        else:
            inverted = not bool(phase_filter['parameters'].get('inverted'))

        c.config.set_value(f'/filters/{filter_name}/parameters/inverted', inverted)
        logger.info(f"Фаза саба {side.upper()}: {'180°' if inverted else '0°'}")

        persist_errors = _persist_sub_param_to_disk(
            filter_name, 'inverted', 'true' if inverted else 'false'
        )
        return jsonify({'status': 'success', 'side': side, 'inverted': inverted, 'persisted': not persist_errors})
    except ValueError as e:
        return jsonify({'status': 'error', 'error': str(e)})
    except Exception as e:
        logger.error(f"Ошибка переключения фазы сабвуфера: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

@app.route("/api/sub/delay", methods=['POST'])
def set_sub_delay():
    """Установить задержку одного из сабвуферов по 'side' ('l'/'r') в мс (0..SUB_DELAY_MAX_MS), живое изменение без перезагрузки конфига"""
    if not CAMILLADSP_AVAILABLE:
        return jsonify({'status': 'error', 'error': 'camilladsp library не установлена'})
    try:
        body = request.get_json(silent=True) or {}
        side = _sub_side_from_request(body)
        filter_name = SUB_DELAY_FILTER_NAMES[side]

        if 'delay_ms' not in body:
            return jsonify({'status': 'error', 'error': 'Не передан параметр delay_ms'})
        delay_ms = float(body['delay_ms'])
        delay_ms = max(0.0, min(SUB_DELAY_MAX_MS, delay_ms))

        c = _camilladsp_client()
        cfg = c.config.active()
        if filter_name not in cfg.get('filters', {}):
            return jsonify({'status': 'error', 'error': f'Фильтр {filter_name} не найден в активном конфиге CamillaDSP'})

        c.config.set_value(f'/filters/{filter_name}/parameters/delay', delay_ms)
        logger.info(f"Задержка саба {side.upper()}: {delay_ms:.1f} мс")

        persist_errors = _persist_sub_param_to_disk(
            filter_name, 'delay', f"{delay_ms:g}"
        )
        return jsonify({'status': 'success', 'side': side, 'delay_ms': delay_ms, 'persisted': not persist_errors})
    except ValueError as e:
        return jsonify({'status': 'error', 'error': str(e)})
    except Exception as e:
        logger.error(f"Ошибка установки задержки сабвуфера: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

# ===== API для задержки основных колонок (ВЧ+НЧ вместе, относительно сабов) =====
# Только пресет Altec 601B биамп (2026-11-08): Sub_Delay_L/R может только
# ДОБАВЛЯТЬ задержку сабам, а не "опередить" время - если по факту нужно
# притормозить колонки относительно сабов (например, после перестановки
# саба бас по АЧХ просел), это единственный способ. У fullrange/coral
# пресетов другая архитектура каналов (другие физические колонки), поэтому
# этот фильтр есть только в Altec-конфиге - эта настройка НЕ общая между
# пресетами, в отличие от фазы/задержки сабов.

MAIN_DELAY_FILTER_NAME = "Main_Delay"
MAIN_DELAY_MAX_MS = 20.0

@app.route("/api/main/status", methods=['GET'])
def get_main_delay_status():
    """Текущая задержка основных колонок (ВЧ+НЧ вместе) в активном конфиге CamillaDSP"""
    if not CAMILLADSP_AVAILABLE:
        return jsonify({'status': 'error', 'error': 'camilladsp library не установлена'})
    try:
        c = _camilladsp_client()
        cfg = c.config.active()
        delay_filter = cfg.get('filters', {}).get(MAIN_DELAY_FILTER_NAME)
        if delay_filter is None:
            return jsonify({'status': 'error', 'error': 'Эта настройка доступна только в пресете Altec 601B биамп'})
        return jsonify({
            'status': 'success',
            'delay_ms': float(delay_filter['parameters'].get('delay', 0)),
            'max_delay_ms': MAIN_DELAY_MAX_MS,
        })
    except Exception as e:
        logger.error(f"Ошибка получения статуса задержки колонок: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

@app.route("/api/main/delay", methods=['POST'])
def set_main_delay():
    """Установить задержку основных колонок (ВЧ+НЧ вместе) в мс (0..MAIN_DELAY_MAX_MS)"""
    if not CAMILLADSP_AVAILABLE:
        return jsonify({'status': 'error', 'error': 'camilladsp library не установлена'})
    try:
        body = request.get_json(silent=True) or {}
        if 'delay_ms' not in body:
            return jsonify({'status': 'error', 'error': 'Не передан параметр delay_ms'})
        delay_ms = float(body['delay_ms'])
        delay_ms = max(0.0, min(MAIN_DELAY_MAX_MS, delay_ms))

        c = _camilladsp_client()
        cfg = c.config.active()
        if MAIN_DELAY_FILTER_NAME not in cfg.get('filters', {}):
            return jsonify({'status': 'error', 'error': 'Эта настройка доступна только в пресете Altec 601B биамп'})

        c.config.set_value(f'/filters/{MAIN_DELAY_FILTER_NAME}/parameters/delay', delay_ms)
        logger.info(f"Задержка основных колонок: {delay_ms:.1f} мс")

        try:
            # Пишем в файл РЕАЛЬНО активного пресета (симлинк active-config.yml),
            # а не в фиксированное имя файла - раньше тут был хардкод на
            # "altec601b-biamp-3000hz.yml" без суффикса версии, которого не
            # существует с тех пор, как пресеты стали версионироваться (v7/v8/
            # v9/v10...) - запись на диск молча проваливалась для всех пресетов.
            active_config_path = os.path.realpath(CAMILLADSP_ACTIVE_CONFIG_LINK)
            _patch_yaml_scalar(active_config_path, MAIN_DELAY_FILTER_NAME, 'delay', f"{delay_ms:g}")
            persisted = True
        except Exception as e:
            logger.error(f"Не удалось сохранить {MAIN_DELAY_FILTER_NAME}.delay на диск: {e}")
            persisted = False

        return jsonify({'status': 'success', 'delay_ms': delay_ms, 'persisted': persisted})
    except Exception as e:
        logger.error(f"Ошибка установки задержки колонок: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

# ===== API для графика АЧХ и проверки headroom активного пресета (2026-12-23) =====
# То же, что раньше считалось вручную одноразовыми scratchpad-скриптами при
# каждой правке EQ (формулы RBJ Audio EQ Cookbook, см. eq_analysis.py) -
# теперь встроено в приложение, чтобы видеть АЧХ и реальный пик стека прямо
# в браузере, без необходимости просить пересчитать это в чате.

EQ_HEADROOM_WARN_DB = -3.0  # выше этого - предупреждение ("мало запаса")
# >0 дБ - суммарный стек усиливает сигнал относительно входа, это и есть
# настоящий риск клиппинга (критично); между WARN и 0 - запас есть, но его
# мало (предупреждение); ниже WARN - безопасно (как весь проект настраивался).

@app.route("/eq")
def eq_page():
    return render_template("eq.html")

@app.route("/api/eq/analysis", methods=['GET'])
def get_eq_analysis():
    """АЧХ (по веткам: фронты Л/П до разделения, твитер/вуфер/саб после
    кроссовера) и пик стека (headroom) активного конфига CamillaDSP."""
    if not CAMILLADSP_AVAILABLE:
        return jsonify({'status': 'error', 'error': 'camilladsp library не установлена'})
    try:
        c = _camilladsp_client()
        cfg = c.config.active()
        result = eq_analysis.analyze(cfg)
        for side in result['headroom'].values():
            peak = side['peak_db']
            side['status'] = 'critical' if peak > 0 else ('warning' if peak > EQ_HEADROOM_WARN_DB else 'good')
        return jsonify({'status': 'success', **result})
    except Exception as e:
        logger.error(f"Ошибка расчёта АЧХ/headroom: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

# ===== API для переключения пресетов CamillaDSP (fullrange/biamp/biampflat/coral) =====
# Раньше единственный способ был CLI-команда camilladsp-switch по SSH - теперь то же
# самое доступно из веба (2026-11-15, по запросу). ВАЖНО: переключение делает полный
# systemctl stop/start camilladsp (через camilladsp-switch), это даёт короткий
# звуковой провал - НЕЗАВИСИМО от текущего источника звука (HDD или живой вход),
# так как CamillaDSP обрабатывает оба одинаково (см. audio-input).
CAMILLADSP_SWITCH_BIN = "/usr/local/bin/camilladsp-switch"
CAMILLADSP_ACTIVE_CONFIG_LINK = "/etc/camilladsp/active-config.yml"
CAMILLADSP_PRESETS = {
    'fullrange': {'label': 'Fullrange Stereo', 'file': 'fullrange-stereo.yml'},
    'biamp': {'label': "Altec 601B биамп (кроссовер 80Гц, EQ по RoomSim 'Слушатель 1', сабы инвертированы)", 'file': 'altec601b-biamp-3000hz.yml'},
    'biampflat': {'label': 'Altec 601B биамп (без EQ, для RoomSim)', 'file': 'altec601b-biamp-3000hz-flat.yml'},
    'coral': {'label': 'Coral 12 TX-50 + MK sub', 'file': 'coral12-tx50-eq.yml'},
}

def _get_active_camilladsp_preset():
    """Определяет ключ активного пресета CamillaDSP по симлинку active-config.yml."""
    try:
        basename = os.path.basename(os.path.realpath(CAMILLADSP_ACTIVE_CONFIG_LINK))
        for key, info in CAMILLADSP_PRESETS.items():
            if info['file'] == basename:
                return key
    except Exception as e:
        logger.error(f"Ошибка определения активного пресета CamillaDSP: {e}")
    return None

@app.route("/api/camilladsp/presets", methods=['GET'])
def get_camilladsp_presets():
    """Список доступных пресетов CamillaDSP и ключ текущего активного."""
    presets = [{'key': key, 'label': info['label']} for key, info in CAMILLADSP_PRESETS.items()]
    return jsonify({'status': 'success', 'presets': presets, 'active': _get_active_camilladsp_preset()})

@app.route("/api/camilladsp/preset/select", methods=['POST'])
def select_camilladsp_preset():
    """Переключить активный пресет CamillaDSP. Вызывает camilladsp-switch <preset>.
    Побочный эффект: camilladsp-switch делает systemctl stop/start camilladsp, из-за
    чего внешний мост входа 1-2/3-4/bluetooth (см. audio-input) теряет свой Loopback
    и падает без авто-перезапуска - запоминаем источник ДО переключения и поднимаем
    мост обратно ПОСЛЕ, чтобы живой вход не замолкал молча (2026-11-15, нашли на
    практике после первого же живого теста; 2026-12-23 - распространено и на bluetooth)."""
    body = request.get_json(silent=True) or {}
    preset = str(body.get('preset', '')).lower()
    if preset not in CAMILLADSP_PRESETS:
        return jsonify({'status': 'error', 'error': f"Неизвестный пресет: {preset}"})
    try:
        source_before = _get_current_audio_source()
    except Exception as e:
        logger.warning(f"Не удалось определить источник звука перед переключением пресета: {e}")
        source_before = 'hdd'
    try:
        result = subprocess.run([CAMILLADSP_SWITCH_BIN, preset],
                                 capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            logger.error(f"Ошибка переключения пресета CamillaDSP: {result.stderr or result.stdout}")
            return jsonify({'status': 'error', 'error': result.stderr or result.stdout})

        logger.info(f"Пресет CamillaDSP переключен на: {preset}")
        bridge_restored = False
        if source_before in ('in12', 'in34', 'bluetooth'):
            try:
                restore = subprocess.run(['/usr/local/bin/audio-input', source_before],
                                          capture_output=True, text=True, timeout=15)
                bridge_restored = restore.returncode == 0
                if not bridge_restored:
                    logger.error(f"Не удалось восстановить мост входа {source_before}: {restore.stderr or restore.stdout}")
            except Exception as e:
                logger.error(f"Исключение при восстановлении моста входа {source_before}: {e}")

        return jsonify({
            'status': 'success',
            'preset': preset,
            'message': result.stdout,
            'source_restored': source_before if bridge_restored else None,
        })
    except Exception as e:
        logger.error(f"Исключение при переключении пресета CamillaDSP: {e}")
        return jsonify({'status': 'error', 'error': str(e)})

# ============================================================
# Управление WiFi-сетями (сканирование, подключение с откатом)
# ============================================================

WIFI_DEVICE = 'wlan0'

network_switch_lock = threading.Lock()
network_switch_state = {
    'in_progress': False,
    'target_ssid': None,
    'started_at': None,
    'result': None,       # None | 'success' | 'failed' | 'rolled_back'
    'error': None,
    'finished_at': None,
}

def _nmcli_split_terse(line):
    """Разбивает строку nmcli -t на поля, учитывая экранирование '\\:' внутри значений."""
    fields = []
    cur = []
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == '\\' and i + 1 < len(line):
            cur.append(line[i + 1])
            i += 2
            continue
        if ch == ':':
            fields.append(''.join(cur))
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    fields.append(''.join(cur))
    return fields

def _get_current_connection_name():
    """Имя активного NetworkManager-подключения на WIFI_DEVICE (или None)."""
    try:
        r = subprocess.run(
            ['nmcli', '-t', '-f', 'GENERAL.CONNECTION', 'device', 'show', WIFI_DEVICE],
            capture_output=True, text=True, timeout=10
        )
        for line in r.stdout.strip().split('\n'):
            if line.startswith('GENERAL.CONNECTION:'):
                name = line.split(':', 1)[1]
                return name if name and name != '--' else None
    except Exception:
        pass
    return None

def _get_current_ssid():
    conn_name = _get_current_connection_name()
    if not conn_name:
        return None
    try:
        r = subprocess.run(
            ['nmcli', '-g', '802-11-wireless.ssid', 'connection', 'show', conn_name],
            capture_output=True, text=True, timeout=10
        )
        ssid = r.stdout.strip()
        return ssid or None
    except Exception:
        return None

def _list_wifi_profile_names():
    """Множество имён всех существующих wifi-профилей NetworkManager."""
    names = set()
    try:
        r = subprocess.run(
            ['nmcli', '-t', '-f', 'NAME,TYPE', 'connection', 'show'],
            capture_output=True, text=True, timeout=10
        )
        for line in r.stdout.strip().split('\n'):
            if not line:
                continue
            parts = _nmcli_split_terse(line)
            if len(parts) >= 2 and parts[1] == '802-11-wireless':
                names.add(parts[0])
    except Exception:
        pass
    return names

def _device_connected_to_ssid(ssid, timeout_s=20, poll_interval=2):
    """Ждёт до timeout_s секунд подтверждения, что устройство реально подключено к ssid
    (состояние connected + совпадение SSID активного профиля + есть маршрут по умолчанию)."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            r = subprocess.run(
                ['nmcli', '-t', '-f', 'GENERAL.STATE,GENERAL.CONNECTION', 'device', 'show', WIFI_DEVICE],
                capture_output=True, text=True, timeout=10
            )
            state_ok = False
            conn_name = None
            for line in r.stdout.strip().split('\n'):
                if line.startswith('GENERAL.STATE:') and '100 (connected)' in line:
                    state_ok = True
                elif line.startswith('GENERAL.CONNECTION:'):
                    conn_name = line.split(':', 1)[1]
            if state_ok and conn_name and conn_name != '--':
                r2 = subprocess.run(
                    ['nmcli', '-g', '802-11-wireless.ssid', 'connection', 'show', conn_name],
                    capture_output=True, text=True, timeout=10
                )
                if r2.stdout.strip() == ssid:
                    r3 = subprocess.run(['ip', 'route', 'show', 'default'], capture_output=True, text=True, timeout=5)
                    if r3.stdout.strip():
                        return True
        except Exception:
            pass
        time.sleep(poll_interval)
    return False

def _bump_connection_priority(conn_name):
    """Поднимает autoconnect-priority подключения выше всех остальных wifi-профилей,
    чтобы оно уверенно побеждало при следующей загрузке, если видно несколько известных сетей."""
    try:
        max_prio = 0
        for name in _list_wifi_profile_names():
            try:
                r = subprocess.run(
                    ['nmcli', '-g', 'connection.autoconnect-priority', 'connection', 'show', name],
                    capture_output=True, text=True, timeout=10
                )
                val = int((r.stdout.strip() or '0'))
                max_prio = max(max_prio, val)
            except Exception:
                continue
        subprocess.run(
            ['sudo', 'nmcli', 'connection', 'modify', conn_name,
             'connection.autoconnect', 'yes',
             'connection.autoconnect-priority', str(max_prio + 10)],
            capture_output=True, text=True, timeout=10
        )
    except Exception as e:
        logger.warning(f"[network] Не удалось поднять приоритет подключения {conn_name}: {e}")

def _do_network_switch(ssid, password):
    logger.info(f"[network] Начинаю переключение WiFi на '{ssid}'")
    previous_connection = _get_current_connection_name()
    profiles_before = _list_wifi_profile_names()

    cmd = ['sudo', 'nmcli', 'device', 'wifi', 'connect', ssid]
    if password:
        cmd += ['password', password]

    connect_ok = False
    connect_error = None
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        connect_ok = (r.returncode == 0)
        if not connect_ok:
            connect_error = (r.stderr or r.stdout or '').strip()
    except subprocess.TimeoutExpired:
        connect_error = 'Таймаут подключения'
    except Exception as e:
        connect_error = str(e)

    verified = connect_ok and _device_connected_to_ssid(ssid, timeout_s=20)

    if connect_ok and verified:
        conn_name = _get_current_connection_name()
        if conn_name:
            _bump_connection_priority(conn_name)
        logger.info(f"[network] Успешно переключились на '{ssid}'")
        with network_switch_lock:
            network_switch_state.update({
                'in_progress': False,
                'result': 'success',
                'error': None,
                'finished_at': time.time(),
            })
        return

    # Не получилось подтвердить подключение - откатываемся на предыдущую сеть
    logger.warning(f"[network] Не удалось подключиться к '{ssid}': {connect_error}. Откатываюсь.")

    profiles_after = _list_wifi_profile_names()
    for name in (profiles_after - profiles_before):
        try:
            subprocess.run(['sudo', 'nmcli', 'connection', 'delete', name],
                            capture_output=True, text=True, timeout=10)
        except Exception:
            pass

    rollback_ok = False
    if previous_connection:
        try:
            r = subprocess.run(['sudo', 'nmcli', 'connection', 'up', previous_connection],
                                capture_output=True, text=True, timeout=30)
            rollback_ok = (r.returncode == 0)
        except Exception:
            pass

    with network_switch_lock:
        network_switch_state.update({
            'in_progress': False,
            'result': 'rolled_back' if rollback_ok else 'failed',
            'error': connect_error or 'Не удалось подтвердить подключение (проверьте пароль)',
            'finished_at': time.time(),
        })
    logger.info(f"[network] Откат {'успешен' if rollback_ok else 'НЕ УДАЛСЯ'} (предыдущая сеть: {previous_connection})")

@app.route('/api/network/scan')
def network_scan():
    """Сканирует эфир и возвращает список видимых WiFi-сетей."""
    try:
        subprocess.run(['sudo', 'nmcli', 'device', 'wifi', 'rescan'],
                        capture_output=True, text=True, timeout=10)
    except Exception:
        pass
    time.sleep(2)

    try:
        result = subprocess.run(
            ['nmcli', '-t', '-f', 'SSID,SIGNAL,SECURITY,IN-USE', 'device', 'wifi', 'list'],
            capture_output=True, text=True, timeout=15
        )
    except Exception as e:
        return jsonify({'status': 'error', 'error': str(e)})

    networks = {}
    for line in result.stdout.strip().split('\n'):
        if not line:
            continue
        parts = _nmcli_split_terse(line)
        if len(parts) < 4:
            continue
        ssid, signal, security, in_use = parts[0], parts[1], parts[2], parts[3]
        if not ssid:
            continue
        try:
            signal_val = int(signal)
        except ValueError:
            signal_val = 0
        active = (in_use.strip() == '*')
        existing = networks.get(ssid)
        if existing is None or signal_val > existing['signal']:
            networks[ssid] = {
                'ssid': ssid,
                'signal': signal_val,
                'security': security if security else 'open',
                'active': active or (existing['active'] if existing else False),
            }
        elif active:
            existing['active'] = True

    network_list = sorted(networks.values(), key=lambda n: (0 if n['active'] else 1, -n['signal']))
    return jsonify({'status': 'success', 'networks': network_list})

@app.route('/api/network/status')
def network_status():
    """Текущее подключение + статус фонового переключения (если идёт)."""
    try:
        ssid = _get_current_ssid()
        conn_name = _get_current_connection_name()
        r = subprocess.run(
            ['nmcli', '-t', '-f', 'GENERAL.STATE', 'device', 'show', WIFI_DEVICE],
            capture_output=True, text=True, timeout=10
        )
        connected = '100 (connected)' in r.stdout
    except Exception as e:
        return jsonify({'status': 'error', 'error': str(e)})

    with network_switch_lock:
        switch_state = dict(network_switch_state)

    return jsonify({
        'status': 'success',
        'connected': connected,
        'ssid': ssid,
        'connection_name': conn_name,
        'switch': switch_state,
    })

@app.route('/api/network/connect', methods=['POST'])
def network_connect():
    """Запускает фоновое переключение на указанную сеть с автоматическим откатом при неудаче."""
    data = request.get_json(silent=True) or {}
    ssid = (data.get('ssid') or '').strip()
    password = data.get('password') or ''

    if not ssid:
        return jsonify({'status': 'error', 'error': 'SSID не указан'}), 400
    if len(ssid) > 64 or len(password) > 128:
        return jsonify({'status': 'error', 'error': 'Слишком длинное значение SSID/пароля'}), 400

    with network_switch_lock:
        if network_switch_state['in_progress']:
            return jsonify({'status': 'error', 'error': 'Переключение сети уже выполняется'}), 409
        network_switch_state.update({
            'in_progress': True,
            'target_ssid': ssid,
            'started_at': time.time(),
            'result': None,
            'error': None,
            'finished_at': None,
        })

    thread = threading.Thread(target=_do_network_switch, args=(ssid, password), daemon=True)
    thread.start()

    return jsonify({
        'status': 'success',
        'message': f'Подключение к "{ssid}" запущено, проверка займёт ~20 секунд'
    })

# Запуск сервера
if __name__ == "__main__":
    logger.info("Запуск Aether Player (простая архитектура)")
    
    # Восстанавливаем ALSA
    try:
        isolated_run(["sudo", "alsactl", "restore"], check=True)
        logger.info("ALSA восстановлено")
    except Exception as e:
        logger.error(f"Ошибка восстановления ALSA: {e}")
    
    # Запускаем MPV
    ensure_mpv_is_running()

    # Запускаем сервер
    logger.info("Запуск веб-сервера на порту 5000")
    if socketio:
        socketio.run(app, host='0.0.0.0', port=5000, debug=False, allow_unsafe_werkzeug=True)
    else:
        app.run(host='0.0.0.0', port=5000, debug=False)
