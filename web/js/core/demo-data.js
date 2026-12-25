/* ==========================================================================
   demo-data.js —— 穿书 2.4 纯净零 Mock 初始状态容器
   --------------------------------------------------------------------------
   仅提供前端响应式仓库冷启动空骨架，零预置假书、零模拟会话、零伪造调用账本。
   真实馆藏、模型状态与自治简报全部由本机 SQLite 服务端 /api/v2/bootstrap 实时同步。
   ========================================================================== */

export function createInitialDemoState() {
  return {
    liveBackend: false,
    scheduler: {
      gpu_state: "GPU_IDLE",
      paused: false,
      foreground_voice_active: false,
      vram_used_mb: 0,
      vram_total_mb: 16384,
      active_model: "gemma12b",
      tok_per_sec: 0.0,
      eta_sec: 0,
      queues: { cpu: 0, llm: 0, comfy: 0, cloud: 0 },
      current: null,
      attention_count: 0,
    },

    settings: {
      theme: "gold",
      autopilot_enabled: true,
      autopilot_watch_inbox: true,
      autopilot_taster_chunks: 3,
      cloud_enabled: false,
      cloud_confirm_before_send: true,
      cloud_usage: "off",
      session_skip_cloud_confirm: false,
      recap_auto_approve_threshold: 85,
      chunk_target_chars: 38000,
      temperature: 0.35,
      timeout_sec: 180,
      max_retries: 2,
      max_chunks_per_wave: 20,
      reader_font_size: 15,
      reader_line_width: "standard",
      language: "zh-CN",
      shelf_rows: ["殿堂封神榜", "家族史诗", "古典仙侠", "都市职场", "世情白描"],
      stage_switches: {
        raw: true,
        split: true,
        tag: true,
        recap: true,
        graph: true,
        dossier: true,
        art: true,
      },
      assistant_names: {
        steward: "馆长",
        classifier: "分类馆员",
        writer: "写作馆员",
        companion: "伴读馆员",
      },
      assistant_permissions: {
        allow_enqueue: true,
        allow_switch_model: true,
        allow_propose_edit: true,
      },
      steward_rules_mode: "autopilot_v30",
      last_backup_at: "尚未执行手动热备份",
      data_dir: "数据",
    },

    models: {
      schema_version: 1,
      active_local: "gemma12b",
      stage_models: {
        split: "gemma12b",
        recap: "gemma12b",
        graph: "gemma12b",
        dossier: "gemma12b",
        tag: "gemma12b",
        art: "gemma12b",
      },
      local: [],
      cloud: [],
    },

    comfy: {
      schema_version: 1,
      base_url: "127.0.0.1:8188",
      last_test_ok: false,
      last_test_note: "未连接本地服务",
      bindings: [],
    },

    taxonomy: {
      literary: ["家族史诗", "世情白描", "历史传奇", "乡土中国", "现代文学"],
      webnovel: ["古典仙侠", "凡人苟道流", "奇幻魔法", "都市职场", "无限流", "群像文"],
    },

    series: [],
    works: [],
    intakePending: [],
    structures: {},
    dualViews: {},
    relations: {},
    persons: {},
    extensionDefinitions: [],
    extensionValues: [],
    tasks: [],
    proposals: [],
    prompts: [],
    doctor: [],
    operationLog: [],
    modelCalls: [],
    bossReportSummary: { unread_count: 0, latest: null },
    assistantSessions: {
      steward: [],
      classifier: [],
      writer: [],
      companion: [],
    },
    characterChats: {},
  };
}
