/* ==========================================================================
   api.js —— 全站唯一的 HTTP 访问层（P0-3，2026-12-05）
   --------------------------------------------------------------------------
   规矩：
   1. 页面不许直接写 fetch()，一律走 window.API
   2. 错误形状沿用服务端 RFC 7807 + 扩展成员（code/slug/title/detail/user_hint/retryable），
      前端不再自拼错误文案
   3. 接口返 501 / not_implemented 时：调用方把控件置灰，title 写「后端未接入：<slug>」，
      不弹错、不静默
   4. 轮询间隔从 /api/config 的 ui.poll_* 取，取不到用默认值；页面卸载时 stop()
   ========================================================================== */

(function () {
  "use strict";

  var DEFAULTS = {
    pollRunningMs: 2000,
    pollIdleMs: 15000
  };

  function parseError(status, body, path) {
    if (body && typeof body === "object" && body.title) {
      body.status = body.status || status;
      return body;
    }
    return {
      type: "about:blank",
      title: status >= 500 ? "服务异常" : "请求失败",
      status: status,
      detail: path,
      instance: path,
      code: 0,
      slug: status === 501 ? "not_implemented" : "http_" + status,
      user_hint: "",
      retryable: status >= 500 || status === 0
    };
  }

  function handleResponse(resp, path) {
    var ct = resp.headers.get("content-type") || "";
    var isJson = ct.indexOf("json") >= 0;
    var read = isJson ? resp.json() : resp.text();
    return read.then(function (data) {
      if (!resp.ok) {
        var err = parseError(resp.status, isJson ? data : null, path);
        return { ok: false, status: resp.status, data: null, error: err };
      }
      return { ok: true, status: resp.status, data: data, error: null };
    });
  }

  function request(method, path, params, body) {
    var url = path;
    if (params) {
      var qs = [];
      for (var k in params) {
        if (params[k] !== undefined && params[k] !== null) {
          qs.push(encodeURIComponent(k) + "=" + encodeURIComponent(params[k]));
        }
      }
      if (qs.length) url += (url.indexOf("?") >= 0 ? "&" : "?") + qs.join("&");
    }

    var opts = { method: method, cache: "no-store" };
    if (body !== undefined && body !== null) {
      opts.headers = { "Content-Type": "application/json; charset=utf-8" };
      opts.body = JSON.stringify(body);
    }

    return fetch(url, opts).then(function (resp) {
      return handleResponse(resp, path);
    }, function (networkErr) {
      return {
        ok: false, status: 0, data: null,
        error: {
          title: "连不上服务", status: 0, detail: String(networkErr),
          code: 0, slug: "network", user_hint: "确认服务还在跑（开图书馆.bat）。",
          retryable: true
        }
      };
    });
  }

  window.API = {
    get: function (path, params) { return request("GET", path, params); },
    post: function (path, body) { return request("POST", path, null, body); },
    put: function (path, body) { return request("PUT", path, null, body); },

    /* 原始字节上传（txt 落盘走这个，不走 JSON） */
    postRaw: function (path, bytes) {
      return fetch(path, {
        method: "POST",
        cache: "no-store",
        headers: { "Content-Type": "application/octet-stream" },
        body: bytes
      }).then(function (resp) {
        return handleResponse(resp, path);
      }, function (networkErr) {
        return {
          ok: false, status: 0, data: null,
          error: {
            title: "连不上服务", status: 0, detail: String(networkErr),
            code: 0, slug: "network", user_hint: "确认服务还在跑（开图书馆.bat）。",
            retryable: true
          }
        };
      });
    },

    /* 501 判定：后端没实现，控件降级而不是报错 */
    isNotImplemented: function (r) {
      return !r.ok && (r.status === 501 ||
        (r.error && (r.error.slug === "not_implemented" || r.error.code === 5002)));
    },

    /* 轮询：fn 返回 Promise，每次结束隔 ms 再来；stop() 停 */
    poll: function (fn, runningMs, idleMs) {
      var timer = null;
      var stopped = false;
      var isRunning = false;   // 由 fn 的返回值决定用哪个间隔

      function tick() {
        if (stopped) return;
        Promise.resolve(fn()).then(function (running) {
          isRunning = !!running;
        }, function () {
          isRunning = false;
        }).then(function () {
          if (stopped) return;
          var ms = isRunning
            ? (runningMs || DEFAULTS.pollRunningMs)
            : (idleMs || DEFAULTS.pollIdleMs);
          timer = setTimeout(tick, ms);
        });
      }
      tick();

      return {
        stop: function () {
          stopped = true;
          if (timer) clearTimeout(timer);
        }
      };
    }
  };
})();
