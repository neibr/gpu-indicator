# gpu-indicator

Виджет-индикатор NVIDIA GPU в верхней панели GNOME Shell (Ubuntu): компактная
строка метрик в панели, SVG-иконка с кольцом утилизации, тёмное всплывающее
окно (dashboard) со всеми метриками, а также интеграция с Ollama и SGLang
(переключение моделей прямо из tray-меню).

Один Python-файл (`gpu_indicator.py`, ~2300 строк), GTK3 + Ayatana
AppIndicator3, без внешних сервисов.

## Что показывает

Строка в панели (обновляется каждые 2 секунды):

```
60°  VRAM 45G  RAM 12G  GPU 48%  12W
```

| Метрика | Источник |
|---|---|
| Температура ядра | nvidia-ml (pynvml) |
| Занятая VRAM | nvidia-ml |
| Занятая системная RAM | /proc/meminfo |
| Загрузка ядра GPU | nvidia-ml |
| Потребление (Вт) | nvidia-ml |

Иконка панели — SVG-кольцо с процентом утилизации GPU; в правом нижнем углу —
бейдж статуса SGLang (какая модель активна / загружается). Заголовки секций
dashboard — собственные монохромные SVG-иконки (чип VRAM, планка RAM,
датчик, молния и т.п.), генерируются в коде через GdkPixbuf.

Устойчивость к ошибкам: недоступные параметры просто скрываются, процесс
никогда не падает из-за одного снявшегося показания.

## Tray-меню

- **Строки моделей Ollama** — живой список загруженных/kept-alive моделей с
  occupying VRAM;
- **«🔧 Применить ollama-override»** — копирует единственный конфиг
  `~/ollama-override.conf` в системный drop-in
  `/etc/systemd/system/ollama.service.d/override.conf`, делает `daemon-reload`
  и рестарт ollama (через `pkexec ollama-override-apply`);
- **Переключение SGLang-вариантов** — `docker stop` текущего контейнера →
  ожидание освобождения VRAM → `docker start` целевого → ожидание
  `GET /health` на хостовом порту.

## Интеграция с Ollama

Единственный конфиг — `~/ollama-override.conf` (правится только он; системный
drop-in вручную не трогается — его копирует скрипт-копировальщик):

```ini
[Service]
Environment="OLLAMA_MAX_LOADED_MODELS=2"   # сколько моделей держать в VRAM
Environment="OLLAMA_NUM_PARALLEL=1"        # параллельных запросов к модели
Environment="OLLAMA_LOAD_TIMEOUT=15m"      # таймаут загрузки
Environment="OLLAMA_KV_CACHE_TYPE=q8_0"    # квант KV cache (q8_0 / q4_0)
Environment="OLLAMA_KEEP_ALIVE=-1"         # -1 = никогда не выгружать
Environment="OLLAMA_GPU_OVERHEAD=0"        # резерв VRAM, байты
```

Кнопка «Применить» в меню виджета запускает
`pkexec ~/bin/ollama-override-apply` (скрипт из этого репозитория), который
копирует конфиг 1-в-1 в drop-in и перезапускает ollama.

## Интеграция с SGLang

Переключаемые варианты (контейнеры docker, все слушают контейнерный порт
30000, проброшенный на хостовый 30002):

| Ключ | Контейнер | Модель |
|---|---|---|
| `daisyrose` | `sglang-daisyrose` | DaisyRose-27B |
| `daisyrose-vision` | `sglang-daisyrose-vision` | DaisyRose-27B-Vision |
| `qwen4` | `sglang-qwen4` | Qwen4-35B-A3B (NVFP4), ctx 256K |
| `qwen4mtp` | `sglang-qwen4-mtp` | Qwen4-35B-A3B-mtp-176k (EAGLE), ctx 176K |

Переключение: stop текущего → polling до освобождения VRAM → start целевого
→ polling `GET /health` на `:30002`. Статус — бейдж на иконке.

## Установка

Зависимости (Ubuntu 24.04+):

```bash
sudo apt install python3-gi gir1.2-ayatana-appindicator3-0.1
pip3 install --user pynvml
```

Файлы:

```bash
# основной скрипт — куда угодно, например:
mkdir -p ~/gpu-indicator
cp gpu_indicator.py ~/gpu-indicator/

# конфиг Ollama (опционально, для кнопки «Применить»):
cp ollama-override.conf.example ~/ollama-override.conf
cp ollama-override-apply ~/bin/ && chmod +x ~/bin/ollama-override-apply
```

> Пути к `~/ollama-override.conf` и `~/bin/ollama-override-apply` захардкожены
> в скриптах — для другого пользователя поправьте константы.

## Автозапуск

Вариант 1 — .desktop (создаётся самой утилитой):

```bash
python3 ~/gpu-indicator/gpu_indicator.py --install
# → ~/.config/autostart/gpu_indicator.desktop
```

Вариант 2 — systemd user unit (`gpu-indicator.service` из репозитория):

```bash
mkdir -p ~/.config/systemd/user
cp gpu-indicator.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now gpu-indicator
```

## CLI-режимы

```bash
gpu_indicator.py            # запустить индикатор
gpu_indicator.py --test     # печать статистики в терминал и выход
gpu_indicator.py --install  # создать .desktop для автозагрузки
gpu_indicator.py --help     # помощь
```

## Требования и ограничения

- Ubuntu 24.04+ / GNOME Shell с расширением `ubuntu-appindicators@ubuntu.com`
  (показывает Ayatana AppIndicator3-иконки в верхней панели);
- NVIDIA GPU с проприетарным драйвером (nvidia-ml/pynvml);
- GTK **3** (не 4) — виджет написан под `gi.require_version("Gtk", "3.0")`;
- кнопки Ollama/SGLang работают только при установленных ollama/docker —
  без них виджет показывает только метрики GPU;
- пути к конфигам захардкожены под конкретного пользователя (см. выше).

## Структура репозитория

| Файл | Назначение |
|---|---|
| `gpu_indicator.py` | Виджет: панель, dashboard, tray-меню, Ollama/SGLang |
| `ollama-override-apply` | pkexec-скрипт: конфиг → systemd drop-in ollama |
| `ollama-override.conf.example` | Шаблон единственного конфига Ollama |
| `gpu-indicator.service` | systemd user unit для автозапуска |
