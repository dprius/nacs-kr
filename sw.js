/* NACS 전국 고속도로 충전소 — Service Worker (network-first, 최소 구성)
 *
 * 원칙: 실시간 데이터는 절대 캐시하지 않는다.
 *  - /api/* (충전 상태 · 차량 상태 · 지도 타일 · 교통 타일 · 접속 통계 · 휴게소 정보)
 *    → 서비스워커가 손대지 않고 그대로 네트워크로 통과시킨다 (브라우저 기본 동작).
 *  - HTML 문서(/) → 항상 네트워크 우선. 네트워크가 될 때만 캐시를 갱신하고,
 *    오프라인일 때만 마지막으로 받아 둔 셸을 보여준다.
 *  - 아이콘 · manifest.json 같은 정적 자산 → 네트워크 우선, 실패 시 캐시.
 */
var CACHE_NAME = 'nacs-shell-v1';
var CACHE_URLS = [
  '/',
  '/manifest.json',
  '/icons/icon-192.png',
  '/icons/icon-512.png',
  '/icons/apple-touch-icon.png'
];

self.addEventListener('install', function (event) {
  event.waitUntil(
    caches.open(CACHE_NAME).then(function (cache) {
      return Promise.all(CACHE_URLS.map(function (url) {
        return fetch(url, { cache: 'no-store' }).then(function (res) {
          if (res && res.ok) return cache.put(url, res);
        }).catch(function () {});
      }));
    }).then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener('activate', function (event) {
  event.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(keys.filter(function (k) { return k !== CACHE_NAME; }).map(function (k) {
        return caches.delete(k);
      }));
    }).then(function () { return self.clients.claim(); })
  );
});

self.addEventListener('fetch', function (event) {
  var req = event.request;
  if (req.method !== 'GET') return;

  var url;
  try { url = new URL(req.url); } catch (e) { return; }
  if (url.origin !== self.location.origin) return;      // 외부 요청은 그대로

  // 실시간 API · 지도 타일 · 교통 타일: 캐시 금지, 네트워크로 직접
  if (url.pathname.indexOf('/api/') === 0) return;

  // 서비스워커/매니페스트 자체는 항상 최신으로
  if (url.pathname === '/sw.js') return;

  // 페이지 이동(HTML): network-first, 오프라인일 때만 캐시 셸
  if (req.mode === 'navigate') {
    event.respondWith(
      fetch(req).then(function (res) {
        if (res && res.ok) {
          var copy = res.clone();
          caches.open(CACHE_NAME).then(function (cache) { cache.put('/', copy); }).catch(function () {});
        }
        return res;
      }).catch(function () {
        return caches.match('/').then(function (cached) {
          return cached || new Response('<h1>오프라인</h1><p>인터넷 연결을 확인해 주세요.</p>',
            { status: 503, headers: { 'Content-Type': 'text/html; charset=utf-8' } });
        });
      })
    );
    return;
  }

  // 그 밖의 정적 자산: network-first, 실패 시 캐시
  event.respondWith(
    fetch(req).then(function (res) {
      if (res && res.ok) {
        var copy = res.clone();
        caches.open(CACHE_NAME).then(function (cache) { cache.put(req, copy); }).catch(function () {});
      }
      return res;
    }).catch(function () {
      return caches.match(req).then(function (cached) {
        return cached || Response.error();
      });
    })
  );
});
