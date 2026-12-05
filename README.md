# music-fixer

Самостоятелно хоствано приложение (Docker), което разпознава песни без тагове или с грешни тагове,
записва правилните ID3/FLAC тагове с MusicBrainz ID, преименува файловете и помага албумите, които
липсват в MusicBrainz, да бъдат добавени там. Направено с мисъл за **българска музика**: българските
изпълнители и заглавия се пишат на кирилица, английските и сръбските остават на латиница.

Работи добре заедно с **Lidarr**: насочваш го към папката с неразпознатите песни на Lidarr. Щом
песента получи MusicBrainz ID, Lidarr я разпознава и подрежда сам.

*English summary at the bottom.*

## Какво прави

1. **Сканира** папката с музиката (`.mp3`, `.flac`).
2. **Разпознава** всяка песен в този ред:
   - **AcoustID** (по звука) → MusicBrainz;
   - другите песни от **същата папка** (ако вече са разпознати като албум);
   - **MusicBrainz по име** (тагове / име на файла / име на папката; българските и на кирилица),
     само ако дължината съвпада;
   - **Discogs** (по желание);
   - **Shazam** → Deezer → отново MusicBrainz.
3. Сигурните резултати отиват в **„Разпознати (сигурни)“**. Прилагаш ги с един бутон (или автоматично
   с `DRY_RUN=false`).
4. Песните, чийто албум **го няма в MusicBrainz**, отиват в **„Чакат MB“**, а албумът в опашка с бутон
   за импорт през [Harmony](https://harmony.pulsewidth.org.uk) (от Deezer) или Discogs. Ти правиш
   импорта, приложението само следи кога албумът ще се появи в MB и тогава допълва таговете.

### Уеб интерфейс

- Табло с броячи и текущата работа.
- Преглед по песни или **по папки** (приложи/пропусни/търси цяла папка).
- **„Търси с тези данни“**: попълваш изпълнител/албум и песента се търси наново с предимство.
- **Плеър** за преслушване на всяка песен.
- **„Върни“**: връща оригиналните тагове и име (байт по байт) на приложена песен.
- **Свързване на албум** от опашката с издание в MB по линк, ако MB вече го има.
- **Дубликати**: групира една и съща песен и мести по-лошите копия в отделна папка (нищо не се трие).
- Разпознава **реалния формат** на повредени/грешно наречени файлове (m4a с име .mp3 и т.н.).
- Таблица **„Изпълнители“** за ръчно изписване (Slavi Trifonov → Слави Трифонов).

## Пускане

Образът се строи автоматично в GitHub и е в `ghcr.io/bachotm/music_fixer`.

```bash
git clone https://github.com/Bachotm/music_fixer.git
cd music_fixer
cp .env.example .env      # попълни пътищата, PUID/PGID и ключовете
docker compose up -d
# уеб интерфейс: http://<сървър>:8095
```

Зад **Traefik** с парола:

```bash
docker compose -f docker-compose.yml -f docker-compose.traefik.yml up -d
```

### Portainer (и от телефона)

**Stacks → Add stack → Repository**

- Repository URL: `https://github.com/Bachotm/music_fixer`
- Compose path: `docker-compose.yml`
- (по желание) Additional paths: `docker-compose.traefik.yml`
- **Environment variables**: тези от `.env.example` (поне `MUSIC_PATH`, `DATA_PATH`, `PUID`,
  `PGID`, `MB_CONTACT`)

За обновяване: **Pull and redeploy** (или включи автоматичното обновяване в Portainer).

## Настройки

Цялата настройка е в променливи на средата. В кода няма пътища или данни от конкретен сървър.

| Променлива | По подразбиране | Описание |
|---|---|---|
| `MUSIC_PATH` | — | Папката с музиката на хоста (монтира се като `/music`) |
| `DATA_PATH` | `./data` | База, резервни копия на таговете, дубликати |
| `PUID` / `PGID` | `1000` | Потребителят, с който се пишат файловете (като на Lidarr) |
| `TZ` | `UTC` | Часова зона, напр. `Europe/Sofia` |
| `PORT` / `BIND_ADDR` | `8095` / `0.0.0.0` | Порт; `127.0.0.1` = само локално |
| `DRY_RUN` | `true` | `true` = само предлага; `false` = прилага сигурните автоматично |
| `RENAME` / `RENAME_PATTERN` | `true` / `{artist} - {title}` | Преименуване на файловете |
| `WORKERS` | `3` | Паралелни нишки |
| `SHAZAM_DELAY` | `8` | Секунди между заявките към Shazam |
| `MB_CONTACT` | — | **Задължително**: имейл за User-Agent към MusicBrainz |
| `ACOUSTID_API_KEY` | — | [acoustid.org/new-application](https://acoustid.org/new-application) |
| `ACOUSTID_USER_KEY` | — | [acoustid.org/api-key](https://acoustid.org/api-key) (изпраща отпечатъци) |
| `DISCOGS_TOKEN` | — | [discogs.com/settings/developers](https://www.discogs.com/settings/developers) |
| `LIDARR_URL` / `LIDARR_API_KEY` | — | Rescan в Lidarr след промени |
| `SCAN_INTERVAL` | `3600` | Секунди между сканиранията |
| `MB_RECHECK_INTERVAL` | `21600` | Колко често се проверява дали албумите вече са в MB |
| `DURATION_TOLERANCE` | `4` | Допустима разлика в дължината (сек) |
| `DUPES_DIR` | `/data/duplicates` | Къде отиват дубликатите |

## Ограничения

- Shazam няма официален API (`shazamio` ползва неофициалния) и е бавен при хиляди песни.
- MusicBrainz позволява около 1 заявка в секунда. Когато търсенето им е претоварено, приложението
  спира на пауза и продължава само.
- Транслитерацията от шльокавица е с речник и евристики. Несигурните случаи отиват за преглед.

## Лиценз

MIT

---

## English summary

music-fixer is a self-hosted Docker app that identifies untagged or badly tagged MP3/FLAC files
(AcoustID, MusicBrainz, Discogs, Shazam/Deezer), writes proper tags with MusicBrainz IDs, renames
the files and queues albums missing from MusicBrainz for import via Harmony or Discogs. It is
built with Bulgarian music in mind (Cyrillic for Bulgarian artists and titles; English and Serbian
stay in Latin script) and works well next to Lidarr. The UI is in Bulgarian. All configuration is
done through environment variables; see `.env.example`.
