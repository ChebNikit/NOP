## NOP 1.4 (сборщик)

Приложение — `source\\NOP_1_4.py`. Изменения сборщика:

- Шаг 5 скачивает дополнительные кодировщики для конвертации: Ghostscript (PostScript), libheif (HEIC/HEIF), Musepack (MPC), Monkey's Audio (APE). Они лежат в `converters\\ghostscript`, `libheif`, `musepack`, `monkeysaudio`; NOP находит их сам.
- Ghostscript и libheif закреплены по SHA-256, Musepack проверяется по MD5 производителя, а SHA-256 первой загрузки запоминается и затем обязателен. Monkey's Audio автоматически не скачивается (пакета в winget нет): установите программу на ПК сборки или положите `MAC.exe` в `cache\\tools\\monkeysaudio`; при неудаче сборщик пишет, что делать.
- Установщик: на странице «Конвертеры файлов» теперь 8 пунктов; программа, которой нет в сборке, показана серой («не входит в эту сборку»). Тихая установка принимает `/ENGINES=...` и с новыми именами.
- Шаг 8: каждая программа запускается на маленьком файле (PDF→PS, PNG→HEIC, WAV→MPC, WAV→APE) и проверяется сигнатура результата.
- Установщик: страница выбора папки теперь показывается и тогда, когда NOP уже установлен (раньше Inno Setup её пропускал). На ней написано, в какую папку NOP установлен, что обновление пойдёт туда же и что при выборе другой папки будет создана новая копия, а прежняя останется на диске. Для чистой установки страница не изменилась.
- Подпись кода: сборщик подписывает NOP.exe, установщик и деинсталлятор (источник сертификата задаётся переменными окружения `NOP_SIGN_PFX`, `NOP_SIGN_THUMBPRINT`, `NOP_SIGN_DLIB` или `NOP_SIGN_CMD`), проверяет подпись и не пишет пароль в журнал. Новые параметры `--no-sign` и `--require-sign`.
- Расширения Blender «Autodesk 3DS format» и «Web3D X3D/VRML2 format» устанавливаются во внутреннюю копию Blender (режим portable) из пакетов в `cache\\tools\\blender-extensions` либо из официального репозитория (если расширение не включилось, сборщик выводит диагностику); NOP принимает оба имени оператора 3DS (`max3ds` и `autodesk_3ds`); при удалении NOP папка `portable` удаляется.
- Новые параметры: `--no-tools`, `--strict-tools`. Отчёт `BUILD_REPORT.json` содержит `converter_tools`.
- Тесты: 67 (было 56), добавлены проверки блокировки, MD5, записи хэша, распаковки, обрезки и самопроверки программ.
- DAE (COLLADA): Blender 5.0 удалил встроенный COLLADA; шаг 5 ставит расширение AssetKit (пакет GitHub Releases, закреплён по SHA-256) во внутренний Blender, NOP конвертирует `.dae` через его операторы. На Blender 4.x расширение не нужно.

## NOP 1.4 (builder, English)

- Step 5 downloads Ghostscript, libheif, Musepack and Monkey's Audio into `converters\\`; NOP finds them by itself.
- Ghostscript and libheif are pinned by SHA-256, Musepack by the vendor's MD5 (its SHA-256 is recorded on first use); Monkey's Audio is not downloaded automatically (no winget package): install it or copy `MAC.exe` into `cache\\tools\\monkeysaudio`.
- The installer's "File converters" page has 8 items; a tool missing from the build is greyed out.
- Installer: the folder page is shown even when NOP is already installed (Inno Setup used to skip it) and says where NOP is installed; choosing another folder installs a new copy and leaves the old one on disk. Fresh installs are unchanged.
- Step 8 runs each tool on a tiny generated file and checks the output signature.
- Code signing of NOP.exe, installer and uninstaller (`NOP_SIGN_*` variables), verified, password never logged; `--no-sign`, `--require-sign`.
- Blender "Autodesk 3DS format" and "Web3D X3D/VRML2 format" extensions are installed into the installer's private Blender (portable mode).
- New switches `--no-tools`, `--strict-tools`; `BUILD_REPORT.json` lists `converter_tools`. 67 unit tests (56 before).
- DAE (COLLADA): Blender 5.0 removed built-in COLLADA; step 5 installs the AssetKit extension (GitHub release package pinned by SHA-256) into the private Blender and NOP converts `.dae` through its operators. Not needed on Blender 4.x.
