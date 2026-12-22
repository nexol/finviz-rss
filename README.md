# Finviz News Full-Text RSS (GitHub Pages)

[`https://finviz.com/news`](https://finviz.com/news)의 뉴스와 블로그 기사를 주기적으로 수집해 **원문 본문을 포함한 RSS 2.0 피드**로 자동 생성하고 GitHub Pages로 배포하는 프로젝트입니다.

## 제공되는 구독 주소

GitHub Pages 배포가 완료되면 아래 3개의 RSS 주소를 RSS 리더(Feedly, Inoreader, Reeder, NetNewsWire, FreshRSS 등)에 등록해 구독할 수 있습니다.

- **전체 (News + Blogs):** `https://<GitHub아이디>.github.io/<저장소이름>/rss.xml`
- **News 전용:** `https://<GitHub아이디>.github.io/<저장소이름>/news.xml`
- **Blogs 전용:** `https://<GitHub아이디>.github.io/<저장소이름>/blogs.xml`

> **참고:** 공개 기사는 `trafilatura`로 본문·이미지·링크를 추출해 `<content:encoded>`와 `<description>` 모두에 담습니다. Bloomberg·WSJ 등 유료 구독(페이월) 또는 언론사 접근 제한이 걸린 기사는 공개 요약(메타 설명)과 원문 링크로 깔끔하게 대체됩니다.

## 배포 방법 (3단계)

1. GitHub에 새 저장소(예: `finviz-rss`, Public 권장 — 무료 계정에서 GitHub Pages 사용)를 만들고 이 코드를 `main` 브랜치로 푸시합니다.
2. GitHub 저장소의 **Settings → Pages → Build and deployment → Source**를 **`GitHub Actions`**로 변경합니다.
3. **Actions** 탭에서 **`Update Finviz Full-Text RSS`** 워크플로가 완료되면(또는 **Run workflow** 실행 후) `https://<GitHub아이디>.github.io/<저장소이름>/rss.xml` 주소로 바로 구독할 수 있습니다.

## 동작 방식

- GitHub Actions가 **30분마다** 자동 실행됩니다(`.github/workflows/update-rss.yml`의 `cron`에서 주기 조정 가능).
- `actions/cache`로 이미 수집한 기사를 캐싱해 매 실행 시 새로 올라온 기사만 빠르게 가져옵니다.
- 생성된 파일(`rss.xml`, `news.xml`, `blogs.xml`, `index.html`)은 git 커밋을 쌓지 않고 GitHub Pages 아티팩트로 바로 배포됩니다.

## 로컬 테스트

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python generate_rss.py --out-dir dist --cache-file cache/articles.json
```
