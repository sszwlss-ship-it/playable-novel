// 转发旧页面的链接和参数，由首页渲染实际页面。
(() => {
  const page = document.body.dataset.entryRoute;
  const params = new URLSearchParams(location.search);
  const home = new URL("./index.html", location.href);
  params.set("nointro", "1");
  home.search = params.toString();

  const workId = params.get("work");
  if (location.hash) {
    home.hash = location.hash;
  } else if (page === "tasks") {
    home.hash = "/tasks";
  } else if (page === "settings") {
    home.hash = `/settings/${encodeURIComponent(params.get("tab") || "models")}`;
  } else if (workId && ["read", "relations", "persons"].includes(page)) {
    home.hash = `/work/${encodeURIComponent(workId)}/${page}`;
  } else {
    home.hash = "/shelf";
  }
  location.replace(home.href);
})();
