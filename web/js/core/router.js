/* ==========================================================================
   router.js —— Hash 路由、注意力预算查询与返回书架位置恢复（05 §5.1 & 06 §〇）
   --------------------------------------------------------------------------
   支持路由：
     #/shelf
     #/tasks
     #/settings  |  #/settings/<tab>
     #/work/<work_id>/read
     #/work/<work_id>/relations
     #/work/<work_id>/persons
   ========================================================================== */

import { store } from "./store.js";
import { bus } from "./events.js";

export function parseHash(rawHash = location.hash) {
  const clean = (rawHash || "#/shelf").replace(/^#/, "");
  const [pathPart, queryPart = ""] = clean.split("?");
  const segs = pathPart.split("/").filter(Boolean);
  const query = Object.fromEntries(new URLSearchParams(queryPart).entries());

  if (segs[0] === "tasks") {
    return { page: "tasks", params: {}, query, isBookPage: false };
  }
  if (segs[0] === "search") {
    return { page: "search", params: {}, query, isBookPage: false };
  }
  if (segs[0] === "settings") {
    return { page: "settings", params: { tab: segs[1] || "models" }, query, isBookPage: false };
  }
  if (segs[0] === "governance") {
    return { page: "governance", params: {}, query, isBookPage: false };
  }
  if (segs[0] === "work" && segs[1]) {
    const sub = ["read", "relations", "persons"].includes(segs[2]) ? segs[2] : "read";
    return {
      page: sub,
      params: { workId: decodeURIComponent(segs[1]) },
      query,
      isBookPage: true,
    };
  }
  return { page: "shelf", params: {}, query, isBookPage: false };
}

class Router {
  constructor() {
    this.current = parseHash();
  }

  init(onRoute) {
    this.onRoute = onRoute;
    window.addEventListener("hashchange", () => {
      const prev = this.current;
      this.current = parseHash();
      if (prev.page === "shelf" && this.current.page !== "shelf") {
        store.shelfMemory.scrollY = window.scrollY || 0;
      }
      this.onRoute(this.current, prev);
      bus.emit("route.changed", this.current);
    });
    this.current = parseHash();
    this.onRoute(this.current, null);
  }

  go(hash) {
    if (this.current.page === "shelf" && !hash.startsWith("#/shelf")) {
      store.shelfMemory.scrollY = window.scrollY || 0;
    }
    if (location.hash === hash) {
      this.current = parseHash(hash);
      if (this.onRoute) this.onRoute(this.current, this.current);
      return;
    }
    location.hash = hash;
  }

  backToShelf() {
    this.go("#/shelf");
    requestAnimationFrame(() => {
      window.scrollTo({ top: store.shelfMemory.scrollY || 0, behavior: "auto" });
    });
  }

  /* 06 §0.1 注意力预算：阅读页绝对静默后台通知与顶栏数字跳动 */
  isQuietReader() {
    return this.current.page === "read";
  }

}

export const router = new Router();
