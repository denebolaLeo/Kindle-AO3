(() => {
  const themeToggle = document.getElementById("theme-toggle");
  const tabButtons = document.querySelectorAll(".tab-btn");
  const tabPanels = document.querySelectorAll(".tab-panel");

  const ao3UrlInput = document.getElementById("ao3-url");
  const btnPreview = document.getElementById("btn-preview");
  const previewBox = document.getElementById("ao3-preview-box");
  const previewTitle = document.getElementById("preview-title");
  const previewAuthor = document.getElementById("preview-author");
  const previewChapters = document.getElementById("preview-chapters");
  const previewWords = document.getElementById("preview-words");
  const previewLang = document.getElementById("preview-lang");
  const previewFandoms = document.getElementById("preview-fandoms");
  const previewSummary = document.getElementById("preview-summary");

  const dropZone = document.getElementById("drop-zone");
  const fileInput = document.getElementById("file-input");
  const selectedFilePill = document.getElementById("selected-file-pill");

  const outputFormatSelect = document.getElementById("output-format");
  const engineSelect = document.getElementById("engine-select");
  const sourceLangSelect = document.getElementById("source-lang");
  const targetLangSelect = document.getElementById("target-lang");
  const apiKeyPanel = document.getElementById("api-key-panel");
  const apiKeyInput = document.getElementById("api-key-input");
  const apiKeyHint = document.getElementById("api-key-hint");
  const modelInput = document.getElementById("model-input");
  const bilingualCheck = document.getElementById("bilingual-check");

  const errorBanner = document.getElementById("error-banner");
  const btnStart = document.getElementById("btn-start");

  const progressCard = document.getElementById("progress-card");
  const jobStatusBadge = document.getElementById("job-status-badge");
  const jobTitle = document.getElementById("job-title");
  const jobAuthor = document.getElementById("job-author");
  const progressPct = document.getElementById("progress-pct");
  const progressFill = document.getElementById("progress-fill");
  const progressStep = document.getElementById("progress-step");
  const elapsedTimeEl = document.getElementById("elapsed-time");
  const downloadBox = document.getElementById("download-box");
  const btnDownloadPrimary = document.getElementById("btn-download-primary");
  const btnDownloadSecondary = document.getElementById("btn-download-secondary");

  let activeTab = "ao3";
  let selectedFile = null;
  let pollTimer = null;
  let elapsedTimer = null;
  let jobStartedAt = 0;
  let activeJobToken = 0;
  let hasServerGeminiKey = false;

  // AO3 Theme switcher: Classic (light) vs Reversi (dark)
  function applyTheme(isDark) {
    document.body.classList.toggle("reversi", isDark);
    themeToggle.textContent = isDark ? "Tema: Reversi (Escuro)" : "Tema: Clássico";
    localStorage.setItem("kindle_ao3_theme", isDark ? "reversi" : "classic");
  }
  applyTheme(localStorage.getItem("kindle_ao3_theme") === "reversi");
  themeToggle.addEventListener("click", () => {
    applyTheme(!document.body.classList.contains("reversi"));
  });

  function updateStartButtonLabel() {
    const fmt = (outputFormatSelect.value || "epub").toUpperCase();
    if (activeTab === "upload" && selectedFile) {
      btnStart.textContent = `Traduzir "${selectedFile.name}" e Gerar ${fmt}`;
    } else if (activeTab === "upload") {
      btnStart.textContent = `Traduzir Arquivo Anexado e Gerar ${fmt}`;
    } else {
      btnStart.textContent = `Traduzir Link do AO3 e Gerar ${fmt}`;
    }
  }

  function showError(msg) {
    if (!msg) {
      errorBanner.classList.add("hidden");
      errorBanner.textContent = "";
      return;
    }
    errorBanner.textContent = msg;
    errorBanner.classList.remove("hidden");
  }

  function switchTab(tabName) {
    activeTab = tabName;
    tabButtons.forEach((b) => {
      const isAct = b.dataset.tab === tabName;
      b.classList.toggle("active", isAct);
      b.setAttribute("aria-selected", String(isAct));
    });
    tabPanels.forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
    showError("");
    updateStartButtonLabel();
  }

  function updateEngineUI() {
    const eng = engineSelect.value;
    if (eng === "google") {
      apiKeyPanel.classList.add("hidden");
    } else {
      apiKeyPanel.classList.remove("hidden");
      modelInput.placeholder = "gemini-2.5-flash";
      const savedKey = localStorage.getItem("kindle_ao3_key_gemini") || "";
      apiKeyInput.value = savedKey;
      if (hasServerGeminiKey && !savedKey) {
        apiKeyInput.placeholder = "Chave Gemini já configurada no servidor (opcional trocar)";
        apiKeyHint.textContent = "✓ Chave Gemini já configurada no servidor. Você pode traduzir direto!";
      } else {
        apiKeyInput.placeholder = "Cole sua chave Gemini (AQ... ou AIza...)";
        apiKeyHint.textContent = "Salva apenas localmente no seu navegador.";
      }
    }
  }

  outputFormatSelect.addEventListener("change", updateStartButtonLabel);
  engineSelect.addEventListener("change", updateEngineUI);
  apiKeyInput.addEventListener("input", () => {
    if (engineSelect.value === "gemini") {
      localStorage.setItem("kindle_ao3_key_gemini", apiKeyInput.value.trim());
    }
    updateEngineUI();
  });
  updateEngineUI();

  fetch("/api/config")
    .then((r) => (r.ok ? r.json() : {}))
    .then((cfg) => {
      hasServerGeminiKey = Boolean(cfg && cfg.has_gemini_key);
      updateEngineUI();
    })
    .catch(() => {});

  tabButtons.forEach((btn) => {
    btn.addEventListener("click", () => {
      stopTimers();
      activeJobToken += 1;
      btnStart.disabled = false;
      switchTab(btn.dataset.tab);
    });
  });

  // Drag & Drop handlers
  dropZone.addEventListener("click", () => fileInput.click());
  dropZone.addEventListener("dragover", (e) => {
    e.preventDefault();
    dropZone.classList.add("drag-over");
  });
  dropZone.addEventListener("dragleave", () => dropZone.classList.remove("drag-over"));
  dropZone.addEventListener("drop", (e) => {
    e.preventDefault();
    dropZone.classList.remove("drag-over");
    if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
      selectFile(e.dataTransfer.files[0]);
    }
  });
  fileInput.addEventListener("change", () => {
    if (fileInput.files && fileInput.files.length > 0) {
      selectFile(fileInput.files[0]);
    }
  });

  function selectFile(file) {
    const lower = file.name.toLowerCase();
    if (
      !lower.endsWith(".epub") &&
      !lower.endsWith(".pdf") &&
      !lower.endsWith(".html") &&
      !lower.endsWith(".htm")
    ) {
      showError("Selecione um arquivo .epub, .pdf ou .html válido.");
      return;
    }
    stopTimers();
    activeJobToken += 1;
    btnStart.disabled = false;
    selectedFile = file;
    switchTab("upload");
    const sizeMb = (file.size / (1024 * 1024)).toFixed(2);
    selectedFilePill.textContent = `${file.name} (${sizeMb} MB)`;
    selectedFilePill.classList.remove("hidden");
    updateStartButtonLabel();
  }
  updateStartButtonLabel();

  btnPreview.addEventListener("click", async () => {
    showError("");
    const url = ao3UrlInput.value.trim();
    if (!url) {
      showError("Cole o link da fanfic do AO3 primeiro.");
      return;
    }

    btnPreview.disabled = true;
    btnPreview.textContent = "Buscando...";
    try {
      const resp = await fetch("/api/preview-ao3", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        throw new Error(data.error || "Não foi possível carregar a fanfic.");
      }

      previewTitle.textContent = data.title;
      previewAuthor.textContent = data.author;
      previewChapters.textContent = data.chapters;
      previewWords.textContent = data.words;
      previewLang.textContent = data.language;
      previewSummary.textContent = data.summary || "Sem sinopse.";

      previewFandoms.innerHTML = "";
      const fandoms = data.fandoms && data.fandoms.length ? data.fandoms : ["Não especificado"];
      fandoms.forEach((f) => {
        const span = document.createElement("span");
        span.className = "fandom-tag";
        span.textContent = f;
        previewFandoms.appendChild(span);
      });

      previewBox.classList.remove("hidden");
    } catch (err) {
      previewBox.classList.add("hidden");
      showError(err.message);
    } finally {
      btnPreview.disabled = false;
      btnPreview.textContent = "Buscar Prévia";
    }
  });

  function formatElapsed(ms) {
    const totalSec = Math.floor(ms / 1000);
    const mins = String(Math.floor(totalSec / 60)).padStart(2, "0");
    const secs = String(totalSec % 60).padStart(2, "0");
    return `${mins}:${secs}`;
  }

  function stopTimers() {
    if (pollTimer) clearInterval(pollTimer);
    if (elapsedTimer) clearInterval(elapsedTimer);
    pollTimer = null;
    elapsedTimer = null;
  }

  function startTrackingJob(jobId, chosenFormat) {
    stopTimers();
    activeJobToken += 1;
    const myToken = activeJobToken;
    jobStartedAt = Date.now();
    progressCard.classList.remove("hidden");
    downloadBox.classList.add("hidden");
    jobStatusBadge.className = "status-badge running";
    jobStatusBadge.textContent = "Traduzindo";
    jobTitle.textContent = "Iniciando tarefa...";
    jobAuthor.textContent = "";
    progressPct.textContent = "0%";
    progressFill.style.width = "0%";
    progressStep.textContent = "Conectando...";
    elapsedTimeEl.textContent = "00:00";

    elapsedTimer = setInterval(() => {
      if (myToken !== activeJobToken) return;
      elapsedTimeEl.textContent = formatElapsed(Date.now() - jobStartedAt);
    }, 500);

    const poll = async () => {
      if (myToken !== activeJobToken) return;
      try {
        const resp = await fetch(`/api/job/${jobId}`);
        if (myToken !== activeJobToken) return;
        const job = await resp.json();
        if (!resp.ok) {
          throw new Error(job.error || "Erro ao consultar progresso.");
        }

        if (job.title) jobTitle.textContent = job.title;
        if (job.author) jobAuthor.textContent = `por ${job.author}`;

        const pct = Math.max(0, Math.min(100, job.progress || 0));
        progressPct.textContent = `${pct}%`;
        progressFill.style.width = `${pct}%`;
        progressStep.textContent = job.current_step || "";

        if (job.status === "done") {
          stopTimers();
          jobStatusBadge.className = "status-badge done";
          jobStatusBadge.textContent = "Concluído";

          const primaryFmt = job.output_format || chosenFormat || "epub";
          const altFmt = primaryFmt === "pdf" ? "epub" : "pdf";

          btnDownloadPrimary.href = `/api/download/${jobId}?format=${primaryFmt}`;
          btnDownloadPrimary.textContent = `Baixar ${primaryFmt.toUpperCase()} Traduzido (.${primaryFmt})`;

          btnDownloadSecondary.href = `/api/download/${jobId}?format=${altFmt}`;
          btnDownloadSecondary.textContent = `Também baixar em ${altFmt.toUpperCase()} (.${altFmt})`;

          downloadBox.classList.remove("hidden");
          btnStart.disabled = false;
        } else if (job.status === "error") {
          stopTimers();
          jobStatusBadge.className = "status-badge error";
          jobStatusBadge.textContent = "Erro";
          showError(job.error || "Falha ao traduzir.");
          btnStart.disabled = false;
        }
      } catch (err) {
        if (myToken !== activeJobToken) return;
        stopTimers();
        showError(err.message);
        btnStart.disabled = false;
      }
    };

    poll();
    pollTimer = setInterval(poll, 1000);
  }

  btnStart.addEventListener("click", async () => {
    showError("");
    const outputFormat = outputFormatSelect.value || "epub";
    const engine = engineSelect.value;
    const apiKey = apiKeyInput.value.trim();
    const model = modelInput.value.trim();
    const sourceLang = sourceLangSelect.value;
    const targetLang = targetLangSelect.value;
    const bilingual = bilingualCheck.checked;

    if (engine === "gemini" && !apiKey && !hasServerGeminiKey) {
      showError("Informe sua chave de API do Google Gemini.");
      return;
    }

    btnStart.disabled = true;

    try {
      let resp;
      if (activeTab === "ao3") {
        const url = ao3UrlInput.value.trim();
        if (!url) {
          throw new Error("Cole o link da fanfic do AO3.");
        }
        resp = await fetch("/api/translate/ao3", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            url,
            output_format: outputFormat,
            engine,
            api_key: apiKey,
            model,
            source_lang: sourceLang,
            target_lang: targetLang,
            bilingual,
          }),
        });
      } else {
        if (!selectedFile) {
          throw new Error("Selecione ou arraste um arquivo .epub, .pdf ou .html primeiro.");
        }
        const formData = new FormData();
        formData.append("file", selectedFile);
        formData.append("output_format", outputFormat);
        formData.append("engine", engine);
        formData.append("api_key", apiKey);
        formData.append("model", model);
        formData.append("source_lang", sourceLang);
        formData.append("target_lang", targetLang);
        formData.append("bilingual", String(bilingual));

        resp = await fetch("/api/translate/upload", {
          method: "POST",
          body: formData,
        });
      }

      const data = await resp.json();
      if (!resp.ok) {
        throw new Error(data.error || "Não foi possível iniciar a tradução.");
      }

      startTrackingJob(data.job_id, outputFormat);
    } catch (err) {
      showError(err.message);
      btnStart.disabled = false;
    }
  });
})();
