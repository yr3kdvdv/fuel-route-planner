# Дорожный граф для routing · подготовка и проверка (B4, #5)

Граф нужен только для отдельного прогона с настоящим OSRM (`make routing-osrm`) и для будущего демо. В Git его нет: `*.osm.pbf` и `*.osrm*` в `.gitignore`. Быстрые тесты (`make test`) обходятся без него — у них свой фиксированный граф `lab2/services/routing/fixtures/demo-graph.json` с синтетическими числами.

## Что подготовлено 16.12.2026 и чем

| Что | Значение |
|---|---|
| Регион | прямоугольник вокруг уезда Яссы: `26.50,46.60,28.20,47.65` (min_lon,min_lat,max_lon,max_lat) |
| Источник | Geofabrik, `https://download.geofabrik.de/europe/romania-latest.osm.pbf`, скачан 15.12.2026 |
| Дата данных | `osmosis_replication_timestamp=2026-12-14T21:21:21Z`, sequence 4998 (заголовок PBF) |
| Контроль исходника | 335 450 075 байт, MD5 `68a04516e841c64d588e319e31a2beda` = опубликованный Geofabrik `.md5`, SHA-256 `f17b3ec69033d80f73c598ab37ea393fc9c51f51cb63086d0d1235bc71fb0cdf` |
| Лицензия и атрибуция | ODbL 1.0, «© участники OpenStreetMap» (`© OpenStreetMap contributors`), https://www.openstreetmap.org/copyright. Граф — производная база данных, при публикации действует та же лицензия |
| Вырезка | osmium-tool 1.15.0 (Debian bookworm), `extract -b … -s complete_ways` → `iasi.osm.pbf`, 15 862 683 байт, SHA-256 `452614ac38567705b575e60cef14455117cf53846e6d1250382f2d9d359e3b5d`, 1 860 567 узлов, 186 482 линии |
| Движок | OSRM `v26.4.0`, образ `ghcr.io/project-osrm/osrm-backend:v26.4.0@sha256:d01fa0c7b74cea5ef89565222840e66c7359e0db1d8a2ff59eb62dec1dc6858e` (arm64 есть в манифесте, на Mac M4 работает без эмуляции) |
| Профиль и алгоритм | встроенный `/opt/car.lua` (автомобиль), MLD: `osrm-extract` → `osrm-partition` → `osrm-customize`, сервер `osrm-routed --algorithm mld` |
| Размер графа | 78 МБ вместе с `iasi.osm.pbf` (файлы `iasi.osrm.*` ≈ 62 МБ) |

Хеш вырезки зависит от версии osmium: другая версия может дать другой SHA-256 при тех же данных. Сверяйте сначала хеш исходника, затем число узлов и линий.

## Память и время (Mac mini M4, Docker Desktop, 10 CPU, 10.7 ГиБ для Docker)

| Шаг | Пик памяти контейнера (cgroup `memory.peak`) | Отчёт OSRM | Время `docker run` |
|---|---:|---:|---:|
| osrm-extract | 452 202 496 байт ≈ 431 МиБ | 407 339 008 байт | 1.60 с |
| osrm-partition | 149 221 376 байт ≈ 142 МиБ | 132 177 920 байт | 0.36 с |
| osrm-customize | 134 344 704 байт ≈ 128 МиБ | 91 058 176 байт | 0.26 с |
| osrm-routed, сразу после старта | 65.3 МиБ (`docker stats`) | — | — |
| osrm-routed после запросов `make routing-osrm` | 89.6 МиБ из лимита 1 ГиБ | — | — |
| routing (сервис) в том же прогоне | 53.1 МиБ из лимита 256 МиБ | — | — |

Вывод: один граф уезда занимает меньше 100 МиБ при работе. Вся Румыния (335 МБ PBF) потребует в разы больше на `osrm-extract`; на этой машине не измерялась.

## Команды подготовки

Каталог графа — любой вне репозитория, например `~/frp-osrm`.

```sh
G=~/frp-osrm; mkdir -p "$G/osm" "$G/graph"
curl -L -o "$G/osm/romania.osm.pbf"     https://download.geofabrik.de/europe/romania-latest.osm.pbf
curl -L -o "$G/osm/romania.osm.pbf.md5" https://download.geofabrik.de/europe/romania-latest.osm.pbf.md5
(cd "$G/osm" && md5 -q romania.osm.pbf && cat romania.osm.pbf.md5)   # две одинаковые суммы
shasum -a 256 "$G/osm/romania.osm.pbf"

# 1. Вырезка региона (osmium-tool из Debian, во временном контейнере)
docker run --rm -v "$G/osm:/in:ro" -v "$G/graph:/out" python:3.12-slim-bookworm sh -c '
  apt-get update -qq && apt-get install -y -qq osmium-tool >/dev/null &&
  osmium extract --overwrite -b 26.50,46.60,28.20,47.65 -s complete_ways -o /out/iasi.osm.pbf /in/romania.osm.pbf &&
  osmium fileinfo -e /out/iasi.osm.pbf | grep -E "Number of (nodes|ways)"'
shasum -a 256 "$G/graph/iasi.osm.pbf"

# 2. Граф OSRM (MLD, профиль автомобиля); в конце каждого шага — пик памяти контейнера
OSRM=ghcr.io/project-osrm/osrm-backend:v26.4.0
for step in "osrm-extract -p /opt/car.lua /data/iasi.osm.pbf" "osrm-partition /data/iasi.osrm" "osrm-customize /data/iasi.osrm"; do
  docker run --rm -v "$G/graph:/data" $OSRM sh -c "$step && cat /sys/fs/cgroup/memory.peak"
done

# 3. Отдельный прогон routing с настоящим OSRM
OSRM_DATA_DIR="$G/graph" make routing-osrm
```

Если `docker` не в PATH, Makefile сам берёт `/Applications/Docker.app/Contents/Resources/bin/docker`; в командах выше подставьте этот путь.

## Что проверяет `make routing-osrm` (факт 16.12.2026, ветка feat/5-routing)

Вход — `lab2/tests/routing/data/osrm-live-iasi.json`: поездка Яссы (47.1585, 27.6014) → Васлуй, север уезда (46.6407, 27.7276), три реальные АЗС из той же выгрузки. Чисел ответа во входе нет.

| Проверка | Ожидание | Факт |
|---|---|---|
| `POST /internal/v1/routes` | 200, метры и секунды OSRM без округления | 66 237.5 м, 4 574.8 с (76.2 мин), 1 188 точек линии, 0.044 с |
| Rompetrol `st-node-11266317758` | — | 19.34 м до линии по прямой, detour_s 0.0 (стоит на маршруте) |
| Helios (GPL) `st-node-614927317` | — | 33.83 м, detour_s 29.1 |
| MOL `st-node-358063604` | дорога ≠ прямая | 39.34 м до линии, detour_s 126.5 (2.1 мин): вдвое дальше Rompetrol по прямой, но дорога даёт 126.5 с против 0 |
| Точка вне графа (Бухарест) | 404 / 422 `no_route` | 404 `no_route`, 422 `no_route`, лог `reason=off_graph` |
| OSRM на паузе (`docker pause`) | 504 `osrm_timeout` < 3 с, `/ready` 503 | 504 за 2.52 с, `/ready` 503 `{"osrm":"down"}` |
| OSRM остановлен | 502 `osrm_error`, `/ready` 503 | 502 за 0.03 с, лог `reason=ConnectError` |
| OSRM снова запущен | `/ready` 200 без перезапуска routing | 200 `{"osrm":"up"}`, маршрут снова 4 574.8 с |

Ограничения. Пример «рядом по прямой, далеко по дороге» на реальном графе найден в черте Ясс (до АЗС 3.8 км от старта), а не на загородной развязке. Почему OSRM добавляет 126.5 с (разделительная полоса, запрет поворота или односторонняя улица), по карте не проверялось. Различие небольшое: 2.1 мин. Среди 81 АЗС прямоугольника пример с большим объездом у станции ближе 300 м к линии на трёх проверенных поездках не найден. Случай «станция в 150 м от трассы, объезд 21 мин» показан только на синтетическом графе `make test`. Отказ `NoRoute` при связной точке (разорванная сеть) на реальном графе не воспроизведён: все проверенные точки внутри прямоугольника связаны; на фикстуре он есть (`st-island-demo`).
