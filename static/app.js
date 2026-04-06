function selectFiles(fileInput, folderInput) {
  const folderFiles = folderInput ? Array.from(folderInput.files || []) : [];
  if (folderFiles.length) {
    return folderFiles;
  }
  return fileInput ? Array.from(fileInput.files || []) : [];
}

function updateMeta(target, files, emptyText) {
  if (!target) return;
  if (!files.length) {
    target.textContent = emptyText;
    return;
  }
  const names = files.slice(0, 3).map((file) => file.webkitRelativePath || file.name);
  const suffix = files.length > 3 ? ` 等 ${files.length} 个文件` : ` 共 ${files.length} 个文件`;
  target.textContent = `${names.join(" / ")}${suffix}`;
}

function bindPickerMeta({
  fileInputId,
  folderInputId,
  targetId,
  emptyText,
}) {
  const fileInput = document.getElementById(fileInputId);
  const folderInput = document.getElementById(folderInputId);
  const target = document.getElementById(targetId);

  const refresh = () => {
    const files = selectFiles(fileInput, folderInput);
    updateMeta(target, files, emptyText);
  };

  if (fileInput) {
    fileInput.addEventListener("change", () => {
      if (fileInput.files.length && folderInput) {
        folderInput.value = "";
      }
      refresh();
    });
  }

  if (folderInput) {
    folderInput.addEventListener("change", () => {
      if (folderInput.files.length && fileInput) {
        fileInput.value = "";
      }
      refresh();
    });
  }
}

function bindSingleFileMeta(inputId, targetId, emptyText) {
  const input = document.getElementById(inputId);
  const target = document.getElementById(targetId);
  if (!input || !target) return;

  const refresh = () => {
    const files = Array.from(input.files || []);
    target.textContent = files.length ? files[0].name : emptyText;
  };

  input.addEventListener("change", () => {
    refresh();
  });
}

function bindRangeValue(inputId, outputId, suffix = "") {
  const input = document.getElementById(inputId);
  const output = document.getElementById(outputId);
  if (!input || !output) return;

  const sync = () => {
    output.textContent = `${input.value}${suffix}`;
  };
  input.addEventListener("input", sync);
  sync();
}

function appendFiles(formData, fieldName, files) {
  files.forEach((file) => {
    formData.append(fieldName, file, file.webkitRelativePath || file.name);
  });
}

async function postForm(endpoint, formData) {
  const response = await fetch(endpoint, {
    method: "POST",
    body: formData,
  });
  const payload = await response.json();
  if (!response.ok || !payload.ok) {
    throw new Error(payload.error || "处理失败。");
  }
  return payload;
}

async function openOutputFolder(jobId) {
  const response = await fetch("/api/open-output", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ jobId }),
  });
  const payload = await response.json();
  if (!response.ok || !payload.ok) {
    throw new Error(payload.error || "无法打开输出目录。");
  }
  return payload;
}

function createSummaryChips(summary) {
  return `
    <div class="summary-grid">
      <div class="summary-chip"><strong>${summary.total}</strong><span>总文件数</span></div>
      <div class="summary-chip"><strong>${summary.processed}</strong><span>成功</span></div>
      <div class="summary-chip"><strong>${summary.skipped}</strong><span>跳过</span></div>
      <div class="summary-chip"><strong>${summary.failed}</strong><span>失败</span></div>
    </div>
  `;
}

function createLogs(logs) {
  if (!logs || !logs.length) {
    return '<p class="footer-note">这次任务没有额外日志。</p>';
  }
  return `<ol class="log-list">${logs.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ol>`;
}

function createGeneratedPreview(payload) {
  const previews = Array.isArray(payload.previews) ? payload.previews : [];
  const previewTotal = payload.previewTotal || previews.length;

  if (!previews.length) {
    return `
      <div class="field" style="margin-top:16px;">
        <label>生成结果预览</label>
        <div class="preview-empty">处理完成后没有可显示的结果预览。</div>
      </div>
    `;
  }

  const cards = previews.map((item) => {
    const name = escapeHtml(item.name || "");
    const url = escapeHtml(item.url || "");
    if (item.type === "video") {
      return `
        <article class="preview-card preview-card-video">
          <video class="preview-media preview-video" src="${url}" controls preload="metadata"></video>
          <div class="preview-name">${name}</div>
        </article>
      `;
    }

    return `
      <article class="preview-card">
        <img class="preview-media" src="${url}" alt="${name}" loading="lazy">
        <div class="preview-name">${name}</div>
      </article>
    `;
  });

  if (previewTotal > previews.length) {
    cards.push(`
      <article class="preview-card preview-card-more">
        <div class="preview-more-count">+${previewTotal - previews.length}</div>
        <div class="preview-name">还有更多结果未展开</div>
      </article>
    `);
  }

  const singleClass = previews.length === 1 && previewTotal === 1 ? " is-single" : "";
  return `
    <div class="field" style="margin-top:16px;">
      <label>生成结果预览</label>
      <div class="preview-wrap">
        <div class="preview-head">已显示 ${previews.length} / ${previewTotal}</div>
        <div class="preview-grid${singleClass}">${cards.join("")}</div>
      </div>
    </div>
  `;
}

function escapeHtml(value) {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function renderResult(container, payload) {
  const downloadLink = payload.zipUrl
    ? `<a class="ghost-button" href="${payload.zipUrl}" download>下载结果 ZIP</a>`
    : "";

  container.innerHTML = `
    <div class="status success">${escapeHtml(payload.message)}</div>
    ${createSummaryChips(payload.summary)}
    ${createGeneratedPreview(payload)}
    <div class="field" style="margin-top:16px;">
      <label>输出目录</label>
      <div class="output-box">${escapeHtml(payload.outputDir)}</div>
    </div>
    <div class="actions" style="margin-top:16px;">
      <button class="ghost-button" type="button" data-open-output="${escapeHtml(payload.jobId)}">打开输出文件夹</button>
      ${downloadLink}
    </div>
    ${createLogs(payload.logs)}
  `;

  const openButton = container.querySelector("[data-open-output]");
  if (openButton) {
    openButton.addEventListener("click", async () => {
      openButton.disabled = true;
      const originalText = openButton.textContent;
      openButton.textContent = "正在打开...";
      try {
        await openOutputFolder(payload.jobId);
        openButton.textContent = "已打开输出文件夹";
      } catch (error) {
        alert(error.message);
        openButton.disabled = false;
        openButton.textContent = originalText;
      }
    });
  }
}

function setStatus(statusNode, message, type = "pending") {
  statusNode.className = `status ${type}`;
  statusNode.textContent = message;
}

function bindAsyncForm({
  formId,
  endpoint,
  resultId,
  statusId,
  buildFormData,
  pendingText,
  successText,
}) {
  const form = document.getElementById(formId);
  const result = document.getElementById(resultId);
  const status = document.getElementById(statusId);
  if (!form || !result || !status) return;

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const submitButton = form.querySelector('button[type="submit"]');
    result.innerHTML = "";
    setStatus(status, pendingText, "pending");
    submitButton.disabled = true;

    try {
      const formData = buildFormData();
      const payload = await postForm(endpoint, formData);
      setStatus(status, successText, "success");
      renderResult(result, payload);
    } catch (error) {
      setStatus(status, error.message, "error");
      result.innerHTML = "";
    } finally {
      submitButton.disabled = false;
    }
  });
}

function requireFiles(files, emptyMessage) {
  if (!files.length) {
    throw new Error(emptyMessage);
  }
}

function initImageWatermarkPage() {
  bindPickerMeta({
    fileInputId: "wm-images",
    folderInputId: "wm-image-folder",
    targetId: "wm-images-meta",
    emptyText: "还没有选择待处理图片。",
  });
  bindSingleFileMeta("wm-watermark", "wm-watermark-meta", "还没有选择水印图片。");
  bindRangeValue("wm-scale", "wm-scale-value", "%");
  bindRangeValue("wm-opacity", "wm-opacity-value", "%");

  bindAsyncForm({
    formId: "image-watermark-form",
    endpoint: "/api/image-watermark",
    resultId: "image-watermark-result",
    statusId: "image-watermark-status",
    pendingText: "正在批量给图片加水印，请稍候...",
    successText: "图片批量加水印已完成。",
    buildFormData: () => {
      const fileInput = document.getElementById("wm-images");
      const folderInput = document.getElementById("wm-image-folder");
      const watermarkInput = document.getElementById("wm-watermark");
      const files = selectFiles(fileInput, folderInput);
      requireFiles(files, "请先选择待处理图片。");
      if (!watermarkInput.files.length) {
        throw new Error("请先选择水印图片。");
      }

      const formData = new FormData();
      appendFiles(formData, "images", files);
      formData.append("watermark", watermarkInput.files[0], watermarkInput.files[0].name);
      formData.append("position", document.getElementById("wm-position").value);
      formData.append("scale_percent", document.getElementById("wm-scale").value);
      formData.append("opacity_percent", document.getElementById("wm-opacity").value);
      formData.append("margin", document.getElementById("wm-margin").value);
      return formData;
    },
  });
}

function initImageResizePage() {
  bindPickerMeta({
    fileInputId: "resize-images",
    folderInputId: "resize-image-folder",
    targetId: "resize-images-meta",
    emptyText: "还没有选择待处理图片。",
  });

  bindAsyncForm({
    formId: "image-resize-form",
    endpoint: "/api/image-resize",
    resultId: "image-resize-result",
    statusId: "image-resize-status",
    pendingText: "正在批量处理图片尺寸和大小，请稍候...",
    successText: "图片尺寸与大小批处理已完成。",
    buildFormData: () => {
      const fileInput = document.getElementById("resize-images");
      const folderInput = document.getElementById("resize-image-folder");
      const files = selectFiles(fileInput, folderInput);
      requireFiles(files, "请先选择待处理图片。");
      const formData = new FormData();
      appendFiles(formData, "images", files);
      return formData;
    },
  });
}

function initNineGridPage() {
  bindSingleFileMeta("grid-image", "grid-image-meta", "还没有选择要拆分的图片。");

  bindAsyncForm({
    formId: "nine-grid-form",
    endpoint: "/api/nine-grid",
    resultId: "nine-grid-result",
    statusId: "nine-grid-status",
    pendingText: "正在生成九宫格，请稍候...",
    successText: "九宫格拆分已完成。",
    buildFormData: () => {
      const input = document.getElementById("grid-image");
      if (!input.files.length) {
        throw new Error("请先选择要拆分的图片。");
      }
      const formData = new FormData();
      formData.append("image", input.files[0], input.files[0].name);
      return formData;
    },
  });
}

function initVideoWatermarkPage() {
  bindPickerMeta({
    fileInputId: "video-files",
    folderInputId: "video-folder",
    targetId: "video-files-meta",
    emptyText: "还没有选择待处理视频。",
  });
  bindSingleFileMeta("video-watermark", "video-watermark-meta", "还没有选择水印图片。");
  bindRangeValue("video-scale", "video-scale-value", "%");
  bindRangeValue("video-opacity", "video-opacity-value", "%");

  bindAsyncForm({
    formId: "video-watermark-form",
    endpoint: "/api/video-watermark",
    resultId: "video-watermark-result",
    statusId: "video-watermark-status",
    pendingText: "正在批量给视频加水印，请稍候。视频任务通常会更久...",
    successText: "视频批量加水印已完成。",
    buildFormData: () => {
      const fileInput = document.getElementById("video-files");
      const folderInput = document.getElementById("video-folder");
      const watermarkInput = document.getElementById("video-watermark");
      const files = selectFiles(fileInput, folderInput);
      requireFiles(files, "请先选择待处理视频。");
      if (!watermarkInput.files.length) {
        throw new Error("请先选择视频水印图片。");
      }

      const formData = new FormData();
      appendFiles(formData, "videos", files);
      formData.append("watermark", watermarkInput.files[0], watermarkInput.files[0].name);
      formData.append("position", document.getElementById("video-position").value);
      formData.append("scale_percent", document.getElementById("video-scale").value);
      formData.append("opacity_percent", document.getElementById("video-opacity").value);
      formData.append("margin", document.getElementById("video-margin").value);
      return formData;
    },
  });
}

document.addEventListener("DOMContentLoaded", () => {
  const page = document.body.dataset.page;
  if (page === "image-watermark") initImageWatermarkPage();
  if (page === "image-resize") initImageResizePage();
  if (page === "nine-grid") initNineGridPage();
  if (page === "video-watermark") initVideoWatermarkPage();
});
