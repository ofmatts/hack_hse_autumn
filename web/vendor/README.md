# Локальные зависимости Markdown

ES-модули из npm включены в репозиторий: frontend работает без сборки и CDN,
включая автономный режим `?demo=1`.

| Файл | Пакет | Версия | Исходный файл |
| --- | --- | --- | --- |
| `marked.js` | [marked](https://www.npmjs.com/package/marked) | 18.4.1 | `lib/marked.esm.js` |
| `purify.js` | [dompurify](https://www.npmjs.com/package/dompurify) | 3.5.1 | `dist/purify.es.mjs` |

Лицензии находятся рядом. При обновлении скачайте фиксированные версии через
`npm pack marked@18.4.1 dompurify@3.5.1 --ignore-scripts`, распакуйте архивы
и замените соответствующие модули и лицензии. Удалите строку `sourceMappingURL`:
отладочные карты в поставку не входят. Затем запустите `npm --prefix tests/e2e test`.

Общий рендерер `../markdown.js` экранирует исходный HTML, отображает картинки
как текст, очищает HTML после разбора Markdown и разрешает ссылки только с
протоколами HTTP, HTTPS и mailto. Ссылки на источники добавляются через DOM API
после очистки, вне кода и гиперссылок.
