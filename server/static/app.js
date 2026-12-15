// ============================================================================
// Transcribe Server Web UI
// ============================================================================

// API base path (relative to current page, works if mounted under any prefix)
const API_BASE = './api/v1';

// API key storage (gate pattern, same semantics as marker-server UI):
// sessionStorage by default — the key lives for this tab only; localStorage
// when "Remember on this computer" is ticked, until cleared via the footer.
const STORAGE_API_KEY='transcribe-server-api-key';
const STORAGE_KEY_REMEMBER='transcribe-server-api-key-remember';
const STORAGE_JOB_ID = 'transcribe_last_job_id';

// DOM Elements
const els = {
    inputTypeRadios: document.querySelectorAll('input[name="input-type"]'),
    dropZone: document.getElementById('drop-zone'),
    fileInput: document.getElementById('file-input'),
    urlInputGroup: document.getElementById('url-input'),
    youtubeInputGroup: document.getElementById('youtube-input'),
    urlInput: document.getElementById('url'),
    youtubeInput: document.getElementById('youtube'),
    modelSelect: document.getElementById('model-select'),
    modelOptions: document.getElementById('model-options'),
    modelOptionsContainer: document.getElementById('model-options-container'),
    timestampsGroup: document.getElementById('timestamps-group'),
    timestampsSelect: document.getElementById('timestamps'),
    languageGroup: document.getElementById('language-group'),
    languageSelect: document.getElementById('language'),
    taskTranslate: document.getElementById('task-translate'),
    taskTranslateGroup: document.getElementById('task-translate-group'),
    removeAds: document.getElementById('remove-ads'),
    outputTranscript: document.getElementById('output-transcript'),
    transcriptFormat: document.getElementById('transcript-format'),
    transcriptFormatGroup: document.getElementById('transcript-format-group'),
    outputAdFree: document.getElementById('output-ad-free'),
    adFreeFormat: document.getElementById('ad-free-format'),
    adFreeFormatGroup: document.getElementById('ad-free-format-group'),
    outputOriginal: document.getElementById('output-original'),
    submitBtn: document.getElementById('submit-btn'),
    progressSection: document.getElementById('progress-section'),
    jobStatus: document.getElementById('job-status'),
    progressBar: document.getElementById('progress-bar'),
    processed: document.getElementById('processed'),
    total: document.getElementById('total'),
    progressStage: document.getElementById('progress-stage'),
    progressHint: document.getElementById('progress-hint'),
    progressJobId: document.getElementById('progress-job-id'),
    progressError: document.getElementById('progress-error'),
    deleteJobBtn: document.getElementById('delete-job-btn'),
    resultSection: document.getElementById('result-section'),
    resultJobId: document.getElementById('result-job-id'),
    resultState: document.getElementById('result-state'),
    resultStarted: document.getElementById('result-started'),
    resultFinished: document.getElementById('result-finished'),
    resultError: document.getElementById('result-error'),
    transcriptArtifact: document.getElementById('transcript-artifact'),
    transcriptFormatResult: document.getElementById('transcript-format-result'),
    adFreeArtifact: document.getElementById('ad-free-artifact'),
    adFreeFormatResult: document.getElementById('ad-free-format-result'),
    originalArtifact: document.getElementById('original-artifact'),
    originalFormatResult: document.getElementById('original-format-result'),
    adSpansSection: document.getElementById('ad-spans-section'),
    adSpans: document.getElementById('ad-spans'),
    newJobBtn: document.getElementById('new-job-btn'),
};

let currentJobId = null;
let pollInterval = null;
let pollFailures = 0;
let availableModels = [];

// ============================================================================
// API Key Gate
// ============================================================================

const gate = {
    root: document.getElementById('gate'),
    app: document.getElementById('app'),
    form: document.getElementById('keyform'),
    input: document.getElementById('api-key-input'),
    remember: document.getElementById('remember-key'),
    status: document.getElementById('key-status'),
    clearBtn: document.getElementById('clear-key'),
};

let authNeeded = true;

function getKey() {
    return (sessionStorage.getItem(STORAGE_API_KEY)
        || localStorage.getItem(STORAGE_API_KEY) || '').trim();
}

function setKey(value, remember) {
    const v = value.trim();
    sessionStorage.removeItem(STORAGE_API_KEY);
    localStorage.removeItem(STORAGE_API_KEY);
    if (remember) {
        localStorage.setItem(STORAGE_KEY_REMEMBER, '1');
        localStorage.setItem(STORAGE_API_KEY, v);
    } else {
        localStorage.removeItem(STORAGE_KEY_REMEMBER);
        sessionStorage.setItem(STORAGE_API_KEY, v);
    }
}

function clearKey() {
    sessionStorage.removeItem(STORAGE_API_KEY);
    localStorage.removeItem(STORAGE_API_KEY);
    localStorage.removeItem(STORAGE_KEY_REMEMBER);
}

function showGate(message) {
    gate.root.classList.add('active');
    gate.app.classList.remove('active');
    gate.status.textContent = message || '';
    gate.input.value = '';
    gate.remember.checked = localStorage.getItem(STORAGE_KEY_REMEMBER) === '1';
    gate.input.focus();
}

function showApp() {
    gate.root.classList.remove('active');
    gate.app.classList.add('active');
    gate.status.textContent = '';
}

// GET /models is the auth-required probe endpoint: unauthenticated it
// answers 401; with a valid key 200; 5xx means the verdict is unavailable,
// not that the key is wrong.
async function validateKey(key) {
    const res = await fetch(`${API_BASE}/models`, {
        headers: { 'Authorization': 'Bearer ' + key },
    });
    if (res.status === 401) return { ok: false, reason: 'invalid' };
    if (res.status === 200) return { ok: true };
    if (res.status >= 500) return { ok: false, reason: 'unavailable' };
    return { ok: false, reason: 'unexpected' };
}

async function authRequired() {
    const res = await fetch(`${API_BASE}/models`);
    return res.status === 401;
}

function setupGateListeners() {
    gate.form.addEventListener('submit', async (e) => {
        e.preventDefault();
        const key = gate.input.value.trim();
        if (!key) return;
        gate.status.textContent = 'Checking…';
        try {
            const verdict = await validateKey(key);
            if (!verdict.ok) {
                gate.status.textContent = verdict.reason === 'unavailable'
                    ? 'API unreachable.'
                    : 'Invalid API key.';
                return;
            }
            setKey(key, gate.remember.checked);
            showApp();
            fetchModels();
        } catch (err) {
            gate.status.textContent = err.message || String(err);
        }
    });

    gate.clearBtn.addEventListener('click', () => {
        clearKey();
        if (authNeeded) {
            showGate('API key cleared.');
        } else {
            showApp();
        }
    });
}

// ============================================================================
// Initialization
// ============================================================================

async function init() {
    // Load last job ID for resuming
    const savedJobId = localStorage.getItem(STORAGE_JOB_ID);
    if (savedJobId) {
        currentJobId = savedJobId;
    }

    setupEventListeners();
    setupGateListeners();

    // Boot the gate: is a key needed, and is a stored one still valid?
    try {
        authNeeded = await authRequired();
    } catch (err) {
        showGate('API unreachable. Try again when the server is up.');
        return;
    }
    if (!authNeeded) {
        showApp();
        await fetchModels();
        resumeSavedJob();
        return;
    }

    const key = getKey();
    if (!key) {
        showGate();
        return;
    }
    try {
        const verdict = await validateKey(key);
        if (!verdict.ok) {
            clearKey();
            showGate(verdict.reason === 'unavailable'
                ? 'API unreachable. Try again when the server is up.'
                : 'That saved key was rejected. Enter a valid API key.');
            return;
        }
    } catch (err) {
        showGate('API unreachable. Try again when the server is up.');
        return;
    }
    showApp();
    await fetchModels();
    resumeSavedJob();
}

function resumeSavedJob() {
    if (!currentJobId) {
        return;
    }
    els.progressSection.style.display = 'block';
    startPolling();
}

// ============================================================================
// API Helpers
// ============================================================================

async function apiFetch(url, options = {}) {
    const headers = {
        'Content-Type': 'application/json',
        ...options.headers,
    };

    // Multipart bodies must not carry a preset Content-Type: the browser
    // has to generate it together with the multipart boundary.
    if (options.body instanceof FormData) {
        delete headers['Content-Type'];
    }

    // Add Bearer token from the gate store (sessionStorage/localStorage)
    const apiKey = getKey();
    if (apiKey) {
        headers['Authorization'] = `Bearer ${apiKey}`;
    }

    const response = await fetch(`${API_BASE}${url}`, { ...options, headers });

    if (response.status === 401) {
        // Central handler: any mid-session rejection drops the stored key
        // and returns the user to the gate (no stale key retry loops).
        clearKey();
        showGate('API key rejected. Enter it again.');
        throw new Error('Invalid API key');
    }

    return response;
}

// Build an Error carrying the server's real error shape. Routes answer
// {"error": {"code", "message", "detail"}} (see server/app.py handlers);
// surface code + message instead of a bare HTTP status.
async function apiError(response, fallback) {
    let message = `${fallback} (HTTP ${response.status})`;
    try {
        const body = await response.json();
        const err = body && body.error;
        if (err && (err.code || err.message)) {
            message = `${fallback}: ${err.code || 'error'} — ${err.message || ''}`.trim();
        }
    } catch (_) {
        /* non-JSON body: keep the status-based message */
    }
    return new Error(message);
}

// ============================================================================
// Models Endpoint
// ============================================================================

async function fetchModels() {
    try {
        const response = await apiFetch('/models');
        const models = await response.json();
        availableModels = Array.isArray(models) ? models : [];

        els.modelSelect.innerHTML = '';
        if (availableModels.length === 0) {
            els.modelSelect.disabled = true;
            els.modelSelect.innerHTML = '<option value="" disabled selected>No models available</option>';
            els.submitBtn.disabled = true;
            return;
        }

        availableModels.forEach(model => {
            const option = document.createElement('option');
            option.value = model.id;
            option.textContent = `${model.family}/${model.variant}`;
            els.modelSelect.appendChild(option);
        });

        els.modelSelect.disabled = false;
        await handleModelChange();
        updateSubmitState();

    } catch (error) {
        console.error('Failed to fetch models:', error);
        availableModels = [];
        els.modelSelect.disabled = true;
        els.modelSelect.innerHTML = '<option value="" disabled selected>Error loading models</option>';
        els.submitBtn.disabled = true;
    }
}

// ============================================================================
// Input Type Handling
// ============================================================================

function setupEventListeners() {
    // Input type change
    els.inputTypeRadios.forEach(radio => {
        radio.addEventListener('change', (e) => {
            handleInputTypeChange(e.target.value);
        });
    });

    // File input change (for drop zone)
    els.fileInput.addEventListener('change', () => {
        if (els.fileInput.files.length > 0) {
            els.dropZone.classList.add('has-file');
        } else {
            els.dropZone.classList.remove('has-file');
        }
        updateSubmitState();
    });

    ['dragenter', 'dragover'].forEach((eventName) => {
        els.dropZone.addEventListener(eventName, (event) => {
            event.preventDefault();
            event.stopPropagation();
            els.dropZone.classList.add('has-file');
        });
    });
    ['dragleave', 'drop'].forEach((eventName) => {
        els.dropZone.addEventListener(eventName, (event) => {
            event.preventDefault();
            event.stopPropagation();
            if (eventName === 'dragleave' && !els.fileInput.files.length) {
                els.dropZone.classList.remove('has-file');
            }
        });
    });
    els.dropZone.addEventListener('drop', (event) => {
        const files = event.dataTransfer && event.dataTransfer.files;
        if (files && files.length) {
            els.fileInput.files = files;
            els.dropZone.classList.add('has-file');
            updateSubmitState();
        }
    });
    const browseLink = els.dropZone.querySelector('.browse-link');
    if (browseLink) {
        browseLink.addEventListener('click', (event) => {
            event.preventDefault();
            event.stopPropagation();
            els.fileInput.click();
        });
    }

    els.urlInput.addEventListener('input', updateSubmitState);
    els.youtubeInput.addEventListener('input', updateSubmitState);

    // Model selection change
    els.modelSelect.addEventListener('change', handleModelChange);

    // Model-gated job options: remember explicit user choices, and re-derive
    // the timestamps default when the subtitle format changes (srt/vtt need
    // timestamps != none).
    els.timestampsSelect.addEventListener('change', () => {
        userTouched.timestamps = true;
    });
    els.transcriptFormat.addEventListener('change', () => {
        if (selectedModel()) updateTimestampsField(selectedModel());
    });

    // Output transcript toggle controls transcript format visibility
    els.outputTranscript.addEventListener('change', () => {
        toggleTranscriptFormat(els.outputTranscript.checked);
    });

    els.outputAdFree.addEventListener('change', () => {
        toggleAdFreeFormat(els.outputAdFree.checked);
    });

    // Initial visibility matches checkbox defaults
    toggleTranscriptFormat(els.outputTranscript.checked);
    toggleAdFreeFormat(els.outputAdFree.checked);

    // Submit button
    els.submitBtn.addEventListener('click', handleSubmit);

    // Delete job button
    els.deleteJobBtn.addEventListener('click', deleteJob);

    // New job button
    els.newJobBtn.addEventListener('click', resetUI);
}

function handleInputTypeChange(type) {
    els.urlInputGroup.style.display = 'none';
    els.youtubeInputGroup.style.display = 'none';
    els.dropZone.style.display = 'none';

    if (type === 'url') {
        els.urlInputGroup.style.display = 'block';
    } else if (type === 'youtube') {
        els.youtubeInputGroup.style.display = 'block';
    } else {
        els.dropZone.style.display = 'block';
    }
    updateSubmitState();
}

function selectedModel() {
    return availableModels.find(m => m.id === els.modelSelect.value) || null;
}

function updateSubmitState() {
    const inputType = document.querySelector('input[name="input-type"]:checked')?.value;
    const hasFile = els.fileInput.files.length > 0;
    const hasUrl = els.urlInput.value.trim() !== '';
    const hasYoutube = els.youtubeInput.value.trim() !== '';
    const hasInput = (inputType === 'file' && hasFile)
        || (inputType === 'url' && hasUrl)
        || (inputType === 'youtube' && hasYoutube);
    els.submitBtn.disabled = !(hasInput && els.modelSelect.value);
}

function timestampsFor(model, transcriptFormat) {
    const kinds = (model && model.capabilities && model.capabilities.timestamp_kinds) || [];
    const fmt = (transcriptFormat || 'json').toLowerCase();
    const prefer = (fmt === 'srt' || fmt === 'vtt')
        ? ['segment', 'word', 'token']
        : ['segment', 'token', 'word', 'none'];
    for (const kind of prefer) {
        if (kinds.includes(kind)) return kind;
    }
    return kinds[0] || 'none';
}

function collectModelOptions() {
    const modelOptions = {};
    els.modelOptionsContainer.querySelectorAll('[name]').forEach(input => {
        if (input.type === 'checkbox') {
            modelOptions[input.name] = input.checked;
        } else if (input.type === 'number') {
            const n = parseInt(input.value, 10);
            if (!Number.isNaN(n)) modelOptions[input.name] = n;
        } else {
            modelOptions[input.name] = input.value;
        }
    });
    return modelOptions;
}

// ============================================================================
// Model Options
// ============================================================================

async function handleModelChange() {
    const model = selectedModel();
    if (!model) {
        updateSubmitState();
        return;
    }

    if (model.model_options && Object.keys(model.model_options).length > 0) {
        els.modelOptions.style.display = 'block';
        generateModelOptions(model.model_options);
    } else {
        els.modelOptions.style.display = 'none';
        els.modelOptionsContainer.innerHTML = '';
    }

    updateJobOptionConstraints(model);

    updateSubmitState();
}

// ============================================================================
// Model-gated job options ("◈ per-model" fields)
//
// These are ordinary top-level job_options keys (timestamps, language, task,
// transcript_format) whose admissible VALUES are gated by the selected
// model's descriptor. The server stays the authority (it 400s anything
// illegal); this keeps the form honest before submit. Never silently
// overwrite a choice the user made for another model: reset only when the
// value is illegal here, and say so.
// ============================================================================

const FORMAT_LABELS = { json: 'JSON', srt: 'SRT', vtt: 'WebVTT', txt: 'Plain text' };
const userTouched = { timestamps: false };

function fillSelect(select, values, labels) {
    select.innerHTML = '';
    values.forEach(value => {
        const option = document.createElement('option');
        option.value = value;
        option.textContent = (labels && labels[value]) || value;
        select.appendChild(option);
    });
}

function markAdjusted(group, note) {
    let el = group.querySelector('.adjusted-note');
    if (!el) {
        el = document.createElement('div');
        el.className = 'adjusted-note';
        group.appendChild(el);
    }
    el.textContent = note;
    setTimeout(() => { el.textContent = ''; }, 5000);
}

function updateTimestampsField(model) {
    const sel = els.timestampsSelect;
    const kinds = (model.capabilities && model.capabilities.timestamp_kinds) || ['none'];
    const had = sel.value;
    fillSelect(sel, kinds);
    const keep = userTouched.timestamps && kinds.includes(had)
        ? had
        : timestampsFor(model, els.transcriptFormat.value);
    sel.value = kinds.includes(keep) ? keep : kinds[0];
    if (had && had !== sel.value) {
        markAdjusted(els.timestampsGroup, `adjusted: this model supports ${kinds.join(', ')}`);
    }
}

function updateLanguageField(model) {
    const sel = els.languageSelect;
    const langs = model.languages || {};
    const values = langs.auto_detect
        ? ['auto', ...(langs.list || [])]
        : [...(langs.list || [])];
    const had = sel.value;
    fillSelect(sel, values);
    const keep = values.includes(had) ? had
        : (values.includes('auto') ? 'auto'
          : (values.includes('en') ? 'en' : values[0]));
    if (keep !== undefined) sel.value = keep;
    sel.disabled = values.length <= 1;
    if (had && had !== sel.value) {
        const n = (langs.list || []).length;
        markAdjusted(els.languageGroup,
            `adjusted: this model speaks ${n > 8 ? `${n} languages` : (langs.list || []).join(', ') || 'no selectable languages'}`);
    }
}

function updateTranslateField(model) {
    const can = Boolean(model.capabilities && model.capabilities.translate);
    els.taskTranslate.disabled = !can;
    if (!can && els.taskTranslate.checked) {
        els.taskTranslate.checked = false;
        markAdjusted(els.taskTranslateGroup, 'disabled: this model cannot translate');
    } else if (!can) {
        els.taskTranslateGroup.title = 'this model cannot translate';
    }
}

function updateTranscriptFormatField(model) {
    const formats = model.transcript_formats || ['json'];
    const had = els.transcriptFormat.value;
    fillSelect(els.transcriptFormat, formats, FORMAT_LABELS);
    if (had && !formats.includes(had)) {
        markAdjusted(els.transcriptFormatGroup, `adjusted: this model emits ${formats.join(', ')}`);
    }
}

function updateJobOptionConstraints(model) {
    updateTimestampsField(model);
    updateLanguageField(model);
    updateTranslateField(model);
    updateTranscriptFormatField(model);
}

function generateModelOptions(modelOptions) {
    els.modelOptionsContainer.innerHTML = '';

    for (const [name, config] of Object.entries(modelOptions)) {
        const optionDiv = document.createElement('div');
        optionDiv.className = 'model-option';

        if (config.type === 'enum') {
            const label = document.createElement('label');
            label.textContent = name;
            optionDiv.appendChild(label);

            const select = document.createElement('select');
            select.name = name;

            config.values.forEach(value => {
                const option = document.createElement('option');
                option.value = value;
                option.textContent = value;
                select.appendChild(option);
            });

            optionDiv.appendChild(select);
        } else if (config.type === 'int') {
            const wrapper = document.createElement('div');
            wrapper.className = 'int-option';

            const label = document.createElement('label');
            label.textContent = `${name} (min: ${config.min}, max: ${config.max})`;
            wrapper.appendChild(label);

            const input = document.createElement('input');
            input.type = 'number';
            input.name = name;
            input.min = config.min;
            input.max = config.max;
            input.value = config.default !== undefined ? config.default : config.min;
            wrapper.appendChild(input);

            optionDiv.appendChild(wrapper);
        } else if (config.type === 'bool') {
            const label = document.createElement('label');
            label.className = 'checkbox-label';
            label.innerHTML = `
                <input type="checkbox" name="${name}" ${config.default ? 'checked' : ''}>
                <span>${name}</span>
            `;
            optionDiv.appendChild(label);
        } else {
            console.warn(`Unknown option type: ${config.type} for ${name}`);
        }

        els.modelOptionsContainer.appendChild(optionDiv);
    }
}

// ============================================================================
// Option Visibility Logic
// ============================================================================

function toggleTranscriptFormat(show) {
    els.transcriptFormatGroup.style.display = show ? 'block' : 'none';
}

function toggleAdFreeFormat(show) {
    els.adFreeFormatGroup.style.display = show ? 'block' : 'none';
}

// ============================================================================
// Job Submission
// ============================================================================

async function handleSubmit() {
    // The gate guarantees a stored key before the form is ever reachable;
    // apiFetch attaches it from storage — nothing to read or save here.
    const modelId = els.modelSelect.value;
    const inputType = document.querySelector('input[name="input-type"]:checked').value;
    const removeAds = els.removeAds.checked;

    // Build outputs list (server literals: transcript, audio, original_audio, ad_detection)
    const outputs = [];
    if (els.outputTranscript.checked) outputs.push('transcript');
    if (els.outputAdFree.checked) outputs.push('audio');
    if (els.outputOriginal.checked) outputs.push('original_audio');
    if (outputs.length === 0) {
        alert('Select at least one output (transcript, ad-free audio, or original audio)');
        return;
    }

    const transcriptFormat = els.transcriptFormat.value;
    const audioFormat = els.adFreeFormat.value;
    // Model-gated job options now come from the (descriptor-constrained) form
    // controls; timestampsFor remains the fallback for untouched defaults.
    const timestamps = els.timestampsSelect.value || timestampsFor(selectedModel(), transcriptFormat);

    // Build job_options (nested under JobCreateRequest)
    const jobOptions = {
        remove_ads: removeAds,
        outputs: outputs,
        timestamps,
    };
    const language = els.languageSelect.value;
    if (language && language !== 'auto') {
        jobOptions.language = language;
    }
    if (els.taskTranslate.checked) {
        jobOptions.task = 'translate';
    }
    if (els.outputTranscript.checked) {
        jobOptions.transcript_format = transcriptFormat;
    }
    if (els.outputAdFree.checked) {
        jobOptions.audio_format = audioFormat;
    }

    jobOptions.model_options = collectModelOptions();
    const modelOptions = jobOptions.model_options;

    // Build input (REAL handler contract: input.kind + file/url/youtube properties)
    let input = { kind: inputType };

    if (inputType === 'file') {
        const file = els.fileInput.files[0];
        if (!file) {
            alert('Please select a file');
            return;
        }
        input.file = {
            filename: file.name,
            content_type: file.type || null,
            size: file.size,
        };
    } else if (inputType === 'url') {
        const url = els.urlInput.value.trim();
        if (!url) {
            alert('Please enter an audio URL');
            return;
        }
        input.url = url;
    } else if (inputType === 'youtube') {
        const youtube = els.youtubeInput.value.trim();
        if (!youtube) {
            alert('Please enter a YouTube URL');
            return;
        }
        input.youtube = youtube;
    }

    try {
        // Prepare body. Both submit modes go through apiFetch so the POST
        // carries the same Authorization header as every other API call.
        let body;

        if (inputType === 'file') {
            // multipart contract (JobCreateMultipart in jobapi.py): the
            // job-options plane is FLATTENED into individual plain form
            // fields; only 'model_options' is JSON-encoded. There is no
            // 'job_options' field in the multipart variant.
            const formData = new FormData();
            formData.append('file', els.fileInput.files[0]);
            formData.append('model', modelId);
            if (outputs.length > 0) formData.append('outputs', outputs.join(','));
            formData.append('remove_ads', String(jobOptions.remove_ads));
            formData.append('timestamps', timestamps);
            formData.append('model_options', JSON.stringify(modelOptions));
            if (els.outputTranscript.checked) {
                formData.append('transcript_format', transcriptFormat);
            }
            if (els.outputAdFree.checked) {
                formData.append('audio_format', audioFormat);
            }
            body = formData;
        } else {
            // JSON contract (JobCreateRequest in jobapi.py): nested input + job_options
            body = JSON.stringify({
                model: modelId,
                input: input,
                job_options: jobOptions,
            });
        }

        const response = await apiFetch('/jobs', {
            method: 'POST',
            body,
        });

        if (!response.ok) {
            throw await apiError(response, 'Job submission failed');
        }

        const data = await response.json();
        const jobId = data.job_id;

        currentJobId = jobId;
        localStorage.setItem(STORAGE_JOB_ID, jobId);
        els.resultSection.style.display = 'none';
        els.progressError.style.display = 'none';
        els.progressBar.style.width = '0%';
        els.progressSection.style.display = 'block';
        startPolling();

    } catch (error) {
        console.error('Job submission error:', error);
        if (error.message !== 'Invalid API key') {
            alert(error.message);  // 401: the central handler re-showed the gate
        }
    }
}

// ============================================================================
// Job Polling
// ============================================================================

function startPolling() {
    if (pollInterval) {
        clearInterval(pollInterval);
    }

    pollFailures = 0;
    pollInterval = setInterval(pollJob, 2000); // Poll every 2 seconds
    pollJob(); // Initial poll
}

async function pollJob() {
    if (!currentJobId) {
        return;
    }

    try {
        const response = await apiFetch(`/jobs/${currentJobId}`);
        if (!response.ok) {
            if (response.status === 404 || response.status === 410) {
                stopPolling();
                localStorage.removeItem(STORAGE_JOB_ID);
                const gone = await apiError(response, 'Job is gone');
                els.progressError.textContent = gone.message;
                els.progressError.style.display = 'block';
                els.deleteJobBtn.style.display = 'none';
                currentJobId = null;
                return;
            }
            pollFailures += 1;
            if (pollFailures >= 5) {
                throw await apiError(response, 'Job status unavailable');
            }
            return;
        }
        pollFailures = 0;
        const job = await response.json();

        updateProgress(job);

        if (job.state === 'succeeded' || job.state === 'failed' || job.state === 'expired') {
            stopPolling();
            showResult(job);
        }

    } catch (error) {
        console.error('Job polling error:', error);
        if (error.message === 'Invalid API key') {
            stopPolling();
            return;
        }
        pollFailures += 1;
        if (pollFailures >= 5) {
            stopPolling();
            els.progressError.textContent = error.message || 'Lost contact with the server while polling';
            els.progressError.style.display = 'block';
        }
    }
}

function stopPolling() {
    if (pollInterval) {
        clearInterval(pollInterval);
        pollInterval = null;
    }
}

function updateProgress(job) {
    els.jobStatus.textContent = job.state;
    const stage = job.stage || 'queued';
    els.progressStage.textContent = `Stage: ${stage}`;
    if (els.progressJobId) {
        els.progressJobId.textContent = job.job_id || currentJobId || '';
    }

    const processed = job.progress ? job.progress.processed_ms : null;
    const total = job.progress ? job.progress.total_ms : null;
    const hasMs = processed !== null && processed !== undefined
        && total !== null && total !== undefined;
    const percent = hasMs && total > 0 ? Math.round((processed / total) * 100) : 0;
    const isRunning = job.state === 'queued' || job.state === 'running';
    const indeterminate = isRunning && percent === 0;

    els.progressBar.classList.toggle('indeterminate', indeterminate);
    els.progressBar.style.width = indeterminate ? '100%' : `${percent}%`;
    els.processed.textContent = hasMs ? processed : '0';
    els.total.textContent = hasMs ? total : '0';

    if (els.progressHint) {
        if (indeterminate && (stage === 'transcribe' || stage === 'queued' || !job.stage)) {
            els.progressHint.textContent =
                'Transcription progress is coarse (0% until the model finishes). Long models such as Qwen can sit here for minutes without the bar moving.';
            els.progressHint.style.display = 'block';
        } else {
            els.progressHint.style.display = 'none';
        }
    }

    if (job.error) {
        els.progressError.textContent = `Error: ${JSON.stringify(job.error)}`;
        els.progressError.style.display = 'block';
    } else {
        els.progressError.style.display = 'none';
    }

    els.deleteJobBtn.textContent = isRunning ? 'Cancel job' : 'Delete job';
    els.deleteJobBtn.style.display = isRunning ? 'block' : 'none';
}

// ============================================================================
// Result Display
// ============================================================================

// Artifact manifest from GET /jobs/{id}/result: kind ('transcript' /
// 'ad_free_audio' / 'original_audio') -> artifact NAME. The manifest is
// the ONLY source of artifact names.
let artifactManifest = {};

function formatJobError(err) {
    if (!err) return '';
    if (typeof err === 'string') return err;
    const code = err.code || '';
    const message = err.message || JSON.stringify(err);
    return [code, message].filter(Boolean).join(' — ');
}

async function showResult(job) {
    els.progressSection.style.display = 'none';
    els.resultSection.style.display = 'block';

    // Update result metadata (status route returns `job_id`, not `id`)
    els.resultJobId.textContent = job.job_id || job.id || currentJobId;
    els.resultState.textContent = job.state;
    els.resultStarted.textContent = job.started_at ? new Date(job.started_at * 1000).toISOString() : 'N/A';
    els.resultFinished.textContent = job.finished_at ? new Date(job.finished_at * 1000).toISOString() : 'N/A';

    // Hidden defaults; the manifest below reveals what actually exists.
    els.transcriptArtifact.style.display = 'none';
    els.adFreeArtifact.style.display = 'none';
    els.originalArtifact.style.display = 'none';
    els.adSpansSection.style.display = 'none';
    if (els.resultError) {
        els.resultError.style.display = 'none';
        els.resultError.textContent = '';
    }
    artifactManifest = {};

    if (job.state !== 'succeeded') {
        if (els.resultError) {
            const text = formatJobError(job.error) || `Job ${job.state}`;
            els.resultError.textContent = text;
            els.resultError.style.display = 'block';
        }
        return;
    }

    // Manifest-driven downloads: read artifact names from the result doc.
    try {
        const response = await apiFetch(`/jobs/${currentJobId}/result`);
        if (!response.ok) {
            throw await apiError(response, 'Failed to load job result');
        }
        const result = await response.json();

        for (const artifact of result.artifacts || []) {
            const name = artifact.name;
            if (!name) continue;
            const type = artifact.type || '';
            if (type === 'transcript') {
                artifactManifest.transcript = name;
                els.transcriptArtifact.style.display = 'block';
                els.transcriptFormatResult.textContent =
                    (name.split('.').pop() || 'json').toUpperCase();
            } else if (type === 'ad_free_audio') {
                artifactManifest.ad_free_audio = name;
                els.adFreeArtifact.style.display = 'block';
                els.adFreeFormatResult.textContent =
                    (name.split('.').pop() || '').toUpperCase();
            } else if (type === 'original_audio') {
                artifactManifest.original_audio = name;
                els.originalArtifact.style.display = 'block';
                if (els.originalFormatResult) {
                    els.originalFormatResult.textContent =
                        (name.split('.').pop() || '').toUpperCase();
                }
            }
        }

        // Ad spans (present only for remove_ads jobs)
        if (result.ad_spans && result.ad_spans.length > 0) {
            els.adSpansSection.style.display = 'block';
            els.adSpans.textContent = JSON.stringify(result.ad_spans, null, 2);
        }

        if (result.error && els.resultError) {
            els.resultError.textContent = formatJobError(result.error);
            els.resultError.style.display = 'block';
        }
        const shown = Object.keys(artifactManifest).length > 0;
        if (!shown && els.resultError && !els.resultError.textContent) {
            els.resultError.textContent = 'Job succeeded but no downloadable artifacts were returned.';
            els.resultError.style.display = 'block';
        }
    } catch (error) {
        if (error.message === 'Invalid API key') return;
        console.error('Result load error:', error);
        if (els.resultError) {
            els.resultError.textContent = error.message || 'Failed to load job result';
            els.resultError.style.display = 'block';
        }
    }
}

// ============================================================================
// Job Actions
// ============================================================================

async function deleteJob() {
    if (!currentJobId) {
        return;
    }

    if (!confirm('Cancel this job? In-progress work will be discarded.')) {
        return;
    }

    try {
        const response = await apiFetch(`/jobs/${currentJobId}`, {
            method: 'DELETE',
        });

        if (response.ok) {
            stopPolling();
            localStorage.removeItem(STORAGE_JOB_ID);
            currentJobId = null;
            resetUI();
            return;
        }
        const err = await response.json().catch(() => ({}));
        const message = err.error?.message || `Cancel failed (${response.status})`;
        throw new Error(message);
    } catch (error) {
        console.error('Delete job error:', error);
        if (error.message === 'Invalid API key') return;
        alert(error.message || 'Failed to cancel job');
    }
}

async function downloadArtifact(kind) {
    if (!currentJobId) {
        return;
    }

    try {
        let name = artifactManifest[kind];
        if (!name) {
            const resultResponse = await apiFetch(`/jobs/${currentJobId}/result`);
            if (!resultResponse.ok) {
                throw await apiError(resultResponse, 'Failed to load job result');
            }
            const result = await resultResponse.json();
            for (const artifact of result.artifacts || []) {
                if (artifact && artifact.name) {
                    artifactManifest[artifact.type] = artifact.name;
                }
            }
            name = artifactManifest[kind];
        }
        if (!name) {
            throw new Error(`No ${kind} artifact for this job`);
        }

        const url = `/jobs/${currentJobId}/artifacts/${encodeURIComponent(name)}`;
        const response = await apiFetch(url);
        if (!response.ok) {
            throw await apiError(response, `Failed to download ${kind}`);
        }

        const blob = await response.blob();
        const blobUrl = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = blobUrl;
        a.download = name;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(blobUrl);

    } catch (error) {
        console.error('Download error:', error);
        if (error.message === 'Invalid API key') return;
        alert(error.message || 'Failed to download artifact');
    }
}

// ============================================================================
// UI Helpers
// ============================================================================

function resetUI() {
    els.resultSection.style.display = 'none';
    els.progressSection.style.display = 'none';
    els.progressBar.style.width = '0%';
    els.progressBar.classList.remove('indeterminate');
    els.progressError.style.display = 'none';
    els.dropZone.classList.remove('has-file');
    if (els.resultError) {
        els.resultError.style.display = 'none';
        els.resultError.textContent = '';
    }
    pollFailures = 0;
    els.deleteJobBtn.style.display = 'none';
    
    // Clear inputs (the API key is gate-managed and survives new jobs)
    els.fileInput.value = '';
    els.urlInput.value = '';
    els.youtubeInput.value = '';
    localStorage.removeItem(STORAGE_JOB_ID);
    currentJobId = null;
    stopPolling();
    updateSubmitState();
}

// ============================================================================
// Start
// ============================================================================

init();
