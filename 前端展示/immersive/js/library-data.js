/* 将真实书籍接口接入 Gemini 原型，示例正文和人物不会进入正式页面。 */
window.LibraryImmersion = {
  data: null,
  mode: 'source',
  lastSaved: '',
  lastRequested: '',
  saveQueue: Promise.resolve(),
  async load() {
    const book = new URLSearchParams(location.search).get('book');
    if (!book) throw new Error('请从书架选择一本书进入。');
    const result = await API.get('/api/immersive', {book});
    if (!result.ok) throw new Error(result.error.user_hint || result.error.title);
    this.data = result.data;
    window.DOSSIER_BOOKS = {[book]: this.data.dossier};
    window.WORLD_HUB_BOOKS = [this.data.book];
    window.IMMERSION_DATA = this.data.immersion;
    window.EXTRA_CHAR_DATA = this.data.extra;
    window.MASTER_DECON_SHEETS = {};
    const state = await API.get('/api/state');
    this.reading = state.ok ? (state.data.reading || {})[book] || {} : {};
    this.mode = readingPosition(this.reading, this.data.hasSource).mode;
    if (this.mode === 'recap' && !this.data.recapChapters.length && this.data.hasSource) this.mode = 'source';
    this.data.book.chapters = this.mode === 'source' ? this.data.sourceChapters : this.data.recapChapters;
    const ui = await API.get('/api/config');
    this.fontSize = ui.ok ? ({'小':'sm','中':'base','大':'lg'}[ui.data.ui.fontSize] || 'base') : 'base';
    return this.data;
  },
  async source(chapter) {
    const result = await API.get('/api/novel', {book:this.data.bookId, chapter:chapter.no});
    if (!result.ok) throw new Error(result.error.title);
    const characters = this.data.dossier.characters;
    return result.data.text.split(/\n+/).filter(Boolean).map(text => ({
      text,
      triggers: characters.filter(c => text.includes(c.id)).slice(0,3).map(c => ({type:'char',charId:c.id,label:'人物档案：'+c.id}))
    }));
  },
  save(chapterIndex, hasRead) {
    if (!hasRead || !this.data.book.chapters.length) return;
    const chapter = this.data.book.chapters[chapterIndex];
    if (!chapter) return;
    const old = this.reading || {};
    const signature = this.mode + ':' + chapter.no;
    if (this.lastRequested === signature) return this.saveQueue;
    this.lastRequested = signature;
    const progress = {lastChunk: old.lastChunk || 1, mode:this.mode, updatedAt:new Date().toISOString()};
    if (this.mode === 'source') progress.originalChapter = chapter.no;
    else progress.lastChunk = chapter.no;
    this.reading = Object.assign({},old,progress);
    const snapshot = {...this.reading};
    this.saveQueue = this.saveQueue.catch(() => {}).then(() =>
      API.put('/api/state', {reading:{[this.data.bookId]:snapshot}})
    ).then(result => {
      if (result.ok) this.lastSaved = signature;
      else if (this.lastRequested === signature) this.lastRequested = '';
      return result;
    }, error => {
      if (this.lastRequested === signature) this.lastRequested = '';
      return {ok:false,error};
    });
    return this.saveQueue;
  },
  error(error) {
    const layer = document.getElementById('libraryLoading');
    layer.hidden = false;
    document.getElementById('libraryLoadingMessage').textContent = error.message || '书籍加载失败，请返回书架重试。';
  }
};
