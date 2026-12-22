const liveContainer = document.getElementById('live-container');
const roomsContainer = document.getElementById('rooms-container');
const configContainer = document.getElementById('config-container');
const recordingsContainer = document.getElementById('recordings-container');
const statusLabel = document.getElementById('runtime-status');
const formAlert = document.getElementById('form-alert');
const editModal = document.getElementById('edit-modal');
const editAlert = document.getElementById('edit-alert');
const playerModal = document.getElementById('player-modal');
const videoPlayer = document.getElementById('video-player');
const playerStatus = document.getElementById('player-status');
const playerDownloadLink = document.getElementById('player-download-link');
const REMUX_EXTENSIONS = new Set(['ts', 'flv', 'mkv']);

function encodeMediaPath(relPath) {
    return String(relPath || '')
        .split('/')
        .map(segment => encodeURIComponent(segment))
        .join('/');
}
const wxSection = document.getElementById('wx-section');
const wxForm = document.getElementById('wx-form');
const wxRoomsContainer = document.getElementById('wx-rooms-container');
const wxAlert = document.getElementById('wx-alert');
const nasSummary = document.getElementById('nas-summary');
const nasSettingsSection = document.getElementById('nas-settings-section');
const nasSettingsForm = document.getElementById('nas-settings-form');
const nasSettingsAlert = document.getElementById('nas-settings-alert');
const nasApplyButton = document.getElementById('nas-apply');
const nasSaveButton = document.getElementById('nas-save');

let batchMode = false;
let selectedRooms = new Set();
let currentTab = 'monitor';
let nasEnabled = false;
let recordingsRequest = 0;
let wxRoomRequest = 0;
let wxMutationPending = false;
let externalSync = false;
let nasSettingsDirty = false;
let nasSettingsVersion = 0;
let nasSettingsBusy = false;
let nasRestartPending = false;
let nasReconnecting = false;
let nasSettingsRequest = 0;

function renderNasSettings(settings, updateInputs = false) {
    externalSync = Boolean(settings.external_sync);
    nasRestartPending = Boolean(settings.restart_pending);
    document.getElementById('nas-sync-path').textContent = settings.sync_path || '—';
    document.getElementById('nas-sync-mode').textContent = externalSync
        ? '本程序仅归档到本地，由 fnOS 同步成品文件。' : '文件由 NAS 归档服务处理。';
    if (updateInputs || (!nasSettingsDirty && !nasSettingsBusy)) {
        document.getElementById('nas-output-folder').value = settings.output_folder || '';
        document.getElementById('nas-wechat-url').value = settings.wechat_url || '';
        document.getElementById('nas-wechat-poll').value = settings.wechat_poll_seconds;
    }
    document.getElementById('nas-settings-status').textContent = nasRestartPending
        ? '设置已保存，点击“应用设置”后生效。' : '当前设置已生效。';
    nasApplyButton.disabled = !nasRestartPending || nasSettingsDirty || nasSettingsBusy || nasReconnecting;
    nasSaveButton.disabled = nasSettingsBusy || nasReconnecting;
}

async function refreshNasSettings() {
    if (nasSettingsBusy || nasReconnecting) return;
    const request = ++nasSettingsRequest;
    try {
        const data = await fetchJSON('/api/nas/settings');
        if (request === nasSettingsRequest && !nasSettingsBusy && !nasReconnecting) renderNasSettings(data.settings);
    } catch (error) {
        if (request === nasSettingsRequest && !nasReconnecting) {
            setAlert(`NAS 设置加载失败：${error.message}`, 'error', nasSettingsAlert);
        }
    }
}

async function waitForNasRestart() {
    for (;;) {
        await new Promise(resolve => setTimeout(resolve, 2000));
        try {
            const data = await fetchJSON('/api/nas/settings');
            if (!data.settings.restart_pending) {
                window.location.reload();
                return;
            }
        } catch {
            // 重启期间服务可能暂时不可用，等待它恢复。
        }
    }
}

nasSettingsForm.addEventListener('input', () => {
    nasSettingsDirty = true;
    nasSettingsVersion++;
    nasApplyButton.disabled = true;
});

nasSettingsForm.addEventListener('submit', async event => {
    event.preventDefault();
    if (nasSettingsBusy || nasReconnecting) return;
    nasSettingsRequest++;
    const version = nasSettingsVersion;
    const payload = {
        output_folder: document.getElementById('nas-output-folder').value,
        wechat_url: document.getElementById('nas-wechat-url').value,
        wechat_poll_seconds: Number(document.getElementById('nas-wechat-poll').value)
    };
    nasSettingsBusy = true;
    nasSaveButton.disabled = true;
    nasApplyButton.disabled = true;
    try {
        const data = await fetchJSON('/api/nas/settings', {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload)
        });
        nasSettingsDirty = version !== nasSettingsVersion;
        nasSettingsBusy = false;
        renderNasSettings(data.settings, !nasSettingsDirty);
        setAlert('设置已保存', 'success', nasSettingsAlert);
    } catch (error) {
        setAlert(`保存失败：${error.message}`, 'error', nasSettingsAlert);
    } finally {
        nasSettingsBusy = false;
        nasSaveButton.disabled = false;
        nasApplyButton.disabled = !nasRestartPending || nasSettingsDirty;
    }
});

nasApplyButton.addEventListener('click', async () => {
    if (nasSettingsBusy || nasSettingsDirty || nasReconnecting || !nasRestartPending) return;
    nasSettingsRequest++;
    nasSettingsBusy = true;
    nasApplyButton.disabled = true;
    nasSaveButton.disabled = true;
    try {
        await fetchJSON('/api/nas/settings/apply', {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
        });
        nasReconnecting = true;
        document.getElementById('nas-settings-status').textContent = '正在应用设置，等待服务恢复…';
        waitForNasRestart();
    } catch (error) {
        setAlert(`应用失败：${error.message}`, 'error', nasSettingsAlert);
        nasApplyButton.disabled = !nasRestartPending || nasSettingsDirty;
        nasSaveButton.disabled = false;
    } finally {
        nasSettingsBusy = false;
    }
});

const AUTH_TOKEN_KEY = 'dlr_auth_token';
const diskWarningBadge = document.getElementById('disk-warning-badge');
const logoutButton = document.getElementById('logout-button');
const cookieHealthSection = document.getElementById('cred-health-section');
const cookieHealthContainer = document.getElementById('cred-health-container');
const loginModal = document.getElementById('login-modal');
const loginForm = document.getElementById('login-form');
const loginAlert = document.getElementById('login-alert');
let authRequired = false;

function getAuthToken() {
    try {
        return localStorage.getItem(AUTH_TOKEN_KEY) || '';
    } catch {
        return '';
    }
}

function setAuthToken(token) {
    try {
        if (token) {
            localStorage.setItem(AUTH_TOKEN_KEY, token);
        } else {
            localStorage.removeItem(AUTH_TOKEN_KEY);
        }
    } catch {
        // 忽略隐私模式下 localStorage 写入失败。
    }
}

function showLoginModal(message = '') {
    authRequired = true;
    if (message) {
        setAlert(message, 'error', loginAlert);
    } else {
        loginAlert.innerHTML = '';
    }
    loginModal.classList.add('show');
}

async function fetchJSON(path, options = {}) {
    const headers = new Headers(options.headers || {});
    const token = getAuthToken();
    if (token && !headers.has('Authorization')) {
        headers.set('Authorization', `Bearer ${token}`);
    }
    const response = await fetch(path, { ...options, headers });
    const data = await response.json();
    if (response.status === 401 && path !== '/api/auth/login') {
        setAuthToken('');
        showLoginModal(data.error || '请先登录控制台');
        throw new Error(data.error || '未认证：请先登录');
    }
    if (!response.ok) {
        throw new Error(data.error || '请求失败');
    }
    return data;
}

function renderLive(liveList) {
    if (!liveList.length) {
        liveContainer.innerHTML = '<p>当前没有正在录制的直播。</p>';
        return;
    }
    const rows = liveList.map(item => {
        const metrics = [
            item.bitrate ? escapeHTML(item.bitrate) : '—',
            item.size_mb > 0 ? `${escapeHTML(item.size_mb)} MB` : ''
        ].filter(Boolean).join(' · ');
        const stallBadge = item.stall_restarts > 0
            ? `<div class="muted">假死重连 ${escapeHTML(item.stall_restarts)} 次</div>`
            : '';
        return `
        <tr>
            <td>
                <div>${escapeHTML(item.anchor_name)}</div>
                <div class="muted">${escapeHTML(item.platform)}</div>
            </td>
            <td>${escapeHTML(item.quality || '未知')}</td>
            <td>${formatDuration(item.duration)}</td>
            <td>
                <div>${metrics || '—'}</div>
                ${stallBadge}
            </td>
            <td>${externalLink(item.live_url, '进入直播')}</td>
        </tr>
    `;
    }).join('');
    liveContainer.innerHTML = `
        <table>
            <thead>
                <tr>
                    <th>主播</th>
                    <th>画质</th>
                    <th>已录制时长</th>
                    <th>码率 / 体积</th>
                    <th>链接</th>
                </tr>
            </thead>
            <tbody>${rows}</tbody>
        </table>
    `;
}

const COOKIE_HEALTH_STYLES = new Map([
    ['ok', { label: '正常', bg: 'rgba(74,222,128,0.15)', color: 'var(--success)' }],
    ['suspect', { label: '疑似失效', bg: 'rgba(251,191,36,0.18)', color: '#fbbf24' }],
    ['invalid', { label: '已失效', bg: 'rgba(248,113,113,0.2)', color: 'var(--danger)' }],
    ['unknown', { label: '待检测', bg: 'rgba(148,163,184,0.16)', color: 'var(--muted)' }]
]);

const diskMeter = document.getElementById('disk-meter');
const diskBarFill = document.getElementById('disk-bar-fill');
const diskMeterText = document.getElementById('disk-meter-text');
const importModal = document.getElementById('import-modal');
const importAlert = document.getElementById('import-alert');
const cookieModal = document.getElementById('cred-modal');
const cookieModalAlert = document.getElementById('cred-modal-alert');
const cookieSectionAlert = document.getElementById('cred-section-alert');
const cookiePlatformSelect = document.getElementById('cred-platform');
const recordingsAlert = document.getElementById('recordings-alert');
const recordingsPagination = document.getElementById('recordings-pagination');
const logsOutput = document.getElementById('logs-output');
const logsMeta = document.getElementById('logs-meta');

let cachedRooms = [];
let cachedLiveByUrl = new Map();
let cachedCookiePlatforms = [];
let cachedRecordings = [];
let cachedArchiveStatus = null;
let currentFolderLayout = 'ip_first';
let currentFolderByTime = false;
let recordingsPage = 1;
let logsRequestId = 0;
let basicSettingsDirty = false;
let probeRetryTimer = null;

const basicSettingsForm = document.getElementById('basic-settings-form');
const basicSettingsAlert = document.getElementById('basic-settings-alert');
const testPushBtn = document.getElementById('test-push-btn');

function formatRelativeTime(isoStr) {
    if (!isoStr) return '';
    const dt = new Date(isoStr);
    if (Number.isNaN(dt.getTime())) return '';
    const diffSec = Math.max(0, Math.floor((Date.now() - dt.getTime()) / 1000));
    if (diffSec < 10) return '刚刚';
    if (diffSec < 60) return `${diffSec}秒前`;
    const diffMin = Math.floor(diffSec / 60);
    if (diffMin < 60) return `${diffMin}分钟前`;
    const diffHr = Math.floor(diffMin / 60);
    if (diffHr < 24) return `${diffHr}小时前`;
    return dt.toLocaleString('zh-CN');
}

function renderBasicSettings(settings) {
    if (!settings) return;
    currentFolderLayout = settings.folder_layout || 'ip_first';
    currentFolderByTime = Boolean(settings.folder_by_time);
    if (basicSettingsDirty) return;
    document.getElementById('bs-delay').value = settings.delay_seconds ?? 600;
    const peakDelayEl = document.getElementById('bs-peak-delay');
    if (peakDelayEl) peakDelayEl.value = settings.peak_delay_seconds ?? settings.delay_seconds ?? 120;
    const peakHoursEl = document.getElementById('bs-peak-hours');
    if (peakHoursEl) peakHoursEl.value = settings.peak_hours || '';
    const quietHoursEl = document.getElementById('bs-quiet-hours');
    if (quietHoursEl) quietHoursEl.value = settings.quiet_hours || '';
    document.getElementById('bs-quality').value = settings.default_quality || '原画';
    document.getElementById('bs-format').value = settings.video_format || 'ts';
    const layoutEl = document.getElementById('bs-folder-layout');
    if (layoutEl) layoutEl.value = currentFolderLayout;
    const byTimeEl = document.getElementById('bs-folder-by-time');
    if (byTimeEl) byTimeEl.checked = currentFolderByTime;
    document.getElementById('bs-split-seconds').value = settings.split_seconds ?? 1800;
    document.getElementById('bs-disk-limit').value = settings.disk_limit_gb ?? 1.0;
    document.getElementById('bs-max-threads').value = settings.max_threads ?? 3;
    document.getElementById('bs-push-channels').value = settings.push_channels || '';
    const scInput = document.getElementById('bs-serverchan-key');
    const scStatus = document.getElementById('bs-serverchan-status');
    if (scInput) scInput.value = '';
    if (scStatus) {
        scStatus.textContent = settings.server_chan_configured
            ? `（已配置${settings.server_chan_mode ? ' · ' + settings.server_chan_mode : ''}，留空保留原密钥）`
            : '（未配置）';
    }
    document.getElementById('bs-split-enabled').checked = Boolean(settings.split_enabled);
    document.getElementById('bs-convert-mp4').checked = Boolean(settings.convert_to_mp4);
    document.getElementById('bs-push-start').checked = Boolean(settings.push_on_start);
    document.getElementById('bs-push-end').checked = Boolean(settings.push_on_end);
    document.getElementById('bs-notify-only').checked = Boolean(settings.notify_only);
    testPushBtn.style.display = settings.test_push_available ? 'inline-block' : 'none';
}

function renderDiskMeter(status) {
    if (typeof status.disk_total_gb !== 'number' || status.disk_total_gb <= 0) {
        diskMeter.classList.remove('show');
        return;
    }
    const usedPct = Math.min(100, Math.max(0, Number(status.disk_used_percent) || 0));
    diskBarFill.style.width = `${usedPct}%`;
    diskBarFill.classList.remove('warn', 'danger');
    if (status.disk_paused || usedPct >= 92) {
        diskBarFill.classList.add('danger');
    } else if (usedPct >= 80) {
        diskBarFill.classList.add('warn');
    }
    diskMeterText.textContent = `磁盘 ${status.disk_used_gb} / ${status.disk_total_gb} GB (${usedPct}%) · 可用 ${status.disk_free_gb} GB`;
    diskMeter.classList.add('show');
}

function openCookieModal(defaultPlatform = '') {
    const list = cachedCookiePlatforms.length
        ? cachedCookiePlatforms
        : [
            { platform: '抖音直播', configured: false },
            { platform: 'B站直播', configured: false },
            { platform: '快手直播', configured: false },
            { platform: '小红书直播', configured: false },
            { platform: '虎牙直播', configured: false },
            { platform: '斗鱼直播', configured: false }
        ];
    cookiePlatformSelect.innerHTML = list.map(item =>
        `<option value="${escapeHTML(item.platform)}">${escapeHTML(item.platform)}${item.configured ? ' (已配置)' : ''}</option>`
    ).join('');
    if (defaultPlatform) {
        cookiePlatformSelect.value = defaultPlatform;
    }
    document.getElementById('cred-value').value = '';
    cookieModalAlert.innerHTML = '';
    cookieModal.classList.add('show');
}

let cachedQrPlatforms = [
    { platform: '抖音直播', mode: 'playwright', label: '抖音 App 扫码', available: true },
    { platform: '快手直播', mode: 'http', label: '快手 App 扫码', available: true },
    { platform: 'B站直播', mode: 'http', label: '哔哩哔哩 App 扫码', available: true },
];
const qrCookieModal = document.getElementById('qr-cred-modal');
const qrModalAlert = document.getElementById('qr-modal-alert');
const qrPlatformSelect = document.getElementById('qr-platform-select');
const qrLoginImg = document.getElementById('qr-login-img');
const qrPlaceholder = document.getElementById('qr-placeholder');
const qrStatusPill = document.getElementById('qr-status-pill');
const qrStatusMessage = document.getElementById('qr-status-message');
const qrTimer = document.getElementById('qr-timer');
const qrRefreshBtn = document.getElementById('qr-refresh-btn');
const qrCloseBtn = document.getElementById('qr-close-btn');
let activeQrSessionId = '';
let qrPollTimer = null;

const QR_STATUS_STYLES = {
    initializing: { label: '准备中', bg: 'rgba(148,163,184,0.2)', color: '#cbd5e1' },
    waiting: { label: '等待扫码', bg: 'rgba(56,189,248,0.2)', color: '#38bdf8' },
    scanned: { label: '已扫码，请确认', bg: 'rgba(245,158,11,0.2)', color: '#fbbf24' },
    success: { label: '登录成功 ✅', bg: 'rgba(52,211,153,0.2)', color: '#34d399' },
    expired: { label: '已过期', bg: 'rgba(251,113,133,0.2)', color: '#fb7185' },
    error: { label: '出错', bg: 'rgba(251,113,133,0.2)', color: '#fb7185' },
    cancelled: { label: '已取消', bg: 'rgba(148,163,184,0.2)', color: '#94a3b8' },
};

function stopQrPolling() {
    if (qrPollTimer) {
        clearInterval(qrPollTimer);
        qrPollTimer = null;
    }
}

async function cancelActiveQrSession() {
    stopQrPolling();
    const sid = activeQrSessionId;
    activeQrSessionId = '';
    if (!sid) return;
    try {
        await fetchJSON('/api/cookies/qr/cancel', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ session_id: sid }),
        });
    } catch {
        // 忽略关闭时取消失败
    }
}

function renderQrState(session) {
    const st = QR_STATUS_STYLES[session.status] || QR_STATUS_STYLES.initializing;
    qrStatusPill.textContent = st.label;
    qrStatusPill.style.background = st.bg;
    qrStatusPill.style.color = st.color;
    qrStatusMessage.textContent = session.message || '';
    if (session.expires_in > 0 && ['initializing', 'waiting', 'scanned'].includes(session.status)) {
        qrTimer.textContent = `剩余 ${session.expires_in} 秒`;
    } else {
        qrTimer.textContent = '';
    }
    if (session.qr_image) {
        qrLoginImg.src = session.qr_image;
        qrLoginImg.style.display = 'block';
        qrPlaceholder.style.display = 'none';
    } else {
        qrLoginImg.style.display = 'none';
        qrPlaceholder.style.display = 'block';
        qrPlaceholder.textContent = session.message || '正在获取二维码...';
    }
}

async function pollQrSession(sessionId) {
    if (!sessionId || sessionId !== activeQrSessionId) return;
    try {
        const data = await fetchJSON(`/api/cookies/qr/status?session_id=${encodeURIComponent(sessionId)}`);
        if (sessionId !== activeQrSessionId) return;
        const sess = data.session;
        renderQrState(sess);
        if (sess.status === 'success') {
            stopQrPolling();
            activeQrSessionId = '';
            setAlert(sess.message || `已自动保存「${sess.platform}」Cookie ✅`, 'success', cookieSectionAlert);
            await refreshAll();
            setTimeout(() => {
                if (qrCookieModal.classList.contains('show') && !activeQrSessionId) {
                    qrCookieModal.classList.remove('show');
                }
            }, 1500);
        } else if (['expired', 'error', 'cancelled'].includes(sess.status)) {
            stopQrPolling();
            activeQrSessionId = '';
        }
    } catch (error) {
        if (sessionId !== activeQrSessionId) return;
        stopQrPolling();
        activeQrSessionId = '';
        setAlert(`轮询扫码状态失败: ${error.message}`, 'error', qrModalAlert);
    }
}

async function startQrSessionForPlatform(platform) {
    await cancelActiveQrSession();
    qrModalAlert.innerHTML = '';
    qrLoginImg.style.display = 'none';
    qrPlaceholder.style.display = 'block';
    qrPlaceholder.textContent = platform === '抖音直播'
        ? '正在启动内置浏览器打开抖音登录页，通常需要 3~6 秒...'
        : '正在获取官方登录二维码...';
    renderQrState({
        status: 'initializing',
        message: qrPlaceholder.textContent,
        qr_image: '',
        expires_in: 0,
    });
    qrRefreshBtn.disabled = true;
    try {
        const data = await fetchJSON('/api/cookies/qr/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ platform }),
        });
        const sess = data.session;
        activeQrSessionId = sess.session_id;
        renderQrState(sess);
        if (!['success', 'expired', 'error', 'cancelled'].includes(sess.status)) {
            qrPollTimer = setInterval(() => pollQrSession(activeQrSessionId), 1500);
        }
    } catch (error) {
        renderQrState({
            status: 'error',
            message: error.message || '无法发起扫码登录',
            qr_image: '',
            expires_in: 0,
        });
        setAlert(error.message || '启动扫码失败', 'error', qrModalAlert);
    } finally {
        qrRefreshBtn.disabled = false;
    }
}

function openQrCookieModal(defaultPlatform = '') {
    const list = cachedQrPlatforms.length ? cachedQrPlatforms : [
        { platform: '抖音直播', available: true },
        { platform: '快手直播', available: true },
        { platform: 'B站直播', available: true },
    ];
    qrPlatformSelect.innerHTML = list.map(item => {
        const suffix = item.available ? '' : '（需浏览器镜像）';
        return `<option value="${escapeHTML(item.platform)}">${escapeHTML(item.platform)}${suffix}</option>`;
    }).join('');
    if (defaultPlatform && list.some(i => i.platform === defaultPlatform)) {
        qrPlatformSelect.value = defaultPlatform;
    }
    qrCookieModal.classList.add('show');
    startQrSessionForPlatform(qrPlatformSelect.value);
}

async function closeQrCookieModal() {
    qrCookieModal.classList.remove('show');
    await cancelActiveQrSession();
}

async function clearPlatformCookie(platform) {
    if (!platform) return;
    if (!confirm(`确定要清除「${platform}」已保存的 Cookie 吗？`)) return;
    try {
        await fetchJSON('/api/cookies/update', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ platform, cookie: '' })
        });
        cookieModal.classList.remove('show');
        setAlert(`已清除「${platform}」Cookie ✅`, 'success', cookieSectionAlert);
        await refreshAll();
    } catch (error) {
        setAlert(`清除失败: ${error.message}`, 'error', cookieSectionAlert);
    }
}

function renderCookieHealth(cookiesMap, platformsList, qrPlatformsList) {
    if (Array.isArray(platformsList)) {
        cachedCookiePlatforms = platformsList;
    }
    if (Array.isArray(qrPlatformsList) && qrPlatformsList.length) {
        cachedQrPlatforms = qrPlatformsList;
    }
    const qrSupportedSet = new Set(cachedQrPlatforms.map(item => item.platform));
    const entries = Object.values(cookiesMap || {});
    cookieHealthSection.hidden = false;
    if (!entries.length) {
        cookieHealthContainer.innerHTML = '<p class="muted">当前尚未配置受监控的平台 Cookie，可点击右上角「扫码获取 Cookie」或「手动更新 / 添加 Cookie」在线配置。</p>';
        return;
    }
    const rows = entries.map(item => {
        const style = COOKIE_HEALTH_STYLES.get(item.state) || COOKIE_HEALTH_STYLES.get('unknown');
        const qrBtn = qrSupportedSet.has(item.platform)
            ? `<button type="button" class="btn-check btn-cred-qr" data-platform="${escapeHTML(item.platform)}">扫码获取</button>`
            : '';
        return `
        <tr>
            <td style="white-space:nowrap;">${escapeHTML(item.platform)}</td>
            <td><span class="pill" style="background:${style.bg};color:${style.color};">${style.label}</span></td>
            <td>${escapeHTML(item.reason || '—')}</td>
            <td class="muted" style="white-space:nowrap;">${escapeHTML(item.checked_at || '—')}</td>
            <td>
                <div class="cred-row-actions">
                    ${qrBtn}
                    <button type="button" class="btn-edit btn-cred-edit" data-platform="${escapeHTML(item.platform)}">手动更新</button>
                    <button type="button" class="btn-delete btn-cred-clear" data-platform="${escapeHTML(item.platform)}">清除</button>
                </div>
            </td>
        </tr>
    `;
    }).join('');
    cookieHealthContainer.innerHTML = `
        <table>
            <thead>
                <tr>
                    <th>平台</th>
                    <th>状态</th>
                    <th>说明</th>
                    <th>最近检测</th>
                    <th>操作</th>
                </tr>
            </thead>
            <tbody>${rows}</tbody>
        </table>
    `;
    cookieHealthContainer.querySelectorAll('.btn-cred-qr').forEach(btn => {
        btn.addEventListener('click', () => openQrCookieModal(btn.dataset.platform));
    });
    cookieHealthContainer.querySelectorAll('.btn-cred-edit').forEach(btn => {
        btn.addEventListener('click', () => openCookieModal(btn.dataset.platform));
    });
    cookieHealthContainer.querySelectorAll('.btn-cred-clear').forEach(btn => {
        btn.addEventListener('click', () => clearPlatformCookie(btn.dataset.platform));
    });
}

const PLATFORM_BADGE_MAP = {
    '抖音直播': { label: '抖音', cls: 'platform-douyin' },
    '抖音': { label: '抖音', cls: 'platform-douyin' },
    'douyin': { label: '抖音', cls: 'platform-douyin' },
    '快手直播': { label: '快手', cls: 'platform-kuaishou' },
    '快手': { label: '快手', cls: 'platform-kuaishou' },
    'kuaishou': { label: '快手', cls: 'platform-kuaishou' },
    '小红书直播': { label: '小红书', cls: 'platform-xhs' },
    '小红书': { label: '小红书', cls: 'platform-xhs' },
    'xiaohongshu': { label: '小红书', cls: 'platform-xhs' },
    '视频号': { label: '视频号', cls: 'platform-wechat' },
    '微信视频号': { label: '视频号', cls: 'platform-wechat' },
    'wxchannels': { label: '视频号', cls: 'platform-wechat' },
    'B站直播': { label: 'B站', cls: 'platform-bilibili' },
    'B站': { label: 'B站', cls: 'platform-bilibili' },
    '虎牙直播': { label: '虎牙', cls: 'platform-huya' },
    '虎牙': { label: '虎牙', cls: 'platform-huya' },
    '斗鱼直播': { label: '斗鱼', cls: 'platform-douyu' },
    '斗鱼': { label: '斗鱼', cls: 'platform-douyu' },
    'TikTok直播': { label: 'TikTok', cls: 'platform-tiktok' },
    'TikTok': { label: 'TikTok', cls: 'platform-tiktok' },
    'YouTube直播': { label: 'YouTube', cls: 'platform-youtube' },
    'YouTube': { label: 'YouTube', cls: 'platform-youtube' },
    'Twitch直播': { label: 'Twitch', cls: 'platform-twitch' },
    'Twitch': { label: 'Twitch', cls: 'platform-twitch' },
};

function getRoomPlatform(room) {
    if (room && room.platform) return room.platform;
    if (room && room.health && room.health.platform) return room.health.platform;
    const u = String((room && room.url) || '').toLowerCase();
    if (u.includes('douyin.com')) return '抖音直播';
    if (u.includes('kuaishou.com')) return '快手直播';
    if (u.includes('bilibili.com')) return 'B站直播';
    if (u.includes('xiaohongshu.com') || u.includes('xhslink.com')) return '小红书直播';
    if (u.includes('huya.com')) return '虎牙直播';
    if (u.includes('douyu.com')) return '斗鱼直播';
    if (u.includes('tiktok.com')) return 'TikTok直播';
    if (u.includes('youtube.com') || u.includes('youtu.be')) return 'YouTube直播';
    if (u.includes('twitch.tv')) return 'Twitch直播';
    return '其他平台';
}

function getRoomPlatformFolder(room) {
    if (room && room.platform_folder) return room.platform_folder;
    const plat = getRoomPlatform(room);
    return (PLATFORM_BADGE_MAP[plat] && PLATFORM_BADGE_MAP[plat].label) || plat || '其他平台';
}

function getRoomEffectiveIp(room) {
    return (room && (room.effective_ip || room.ip || room.anchor)) || '未命名';
}

function renderPlatformBadge(platform) {
    const info = PLATFORM_BADGE_MAP[platform] || { label: platform || '其他', cls: '' };
    return `<span class="platform-badge ${info.cls}">${escapeHTML(info.label)}</span>`;
}

function syncIpSuggestions(rooms) {
    const datalist = document.getElementById('ip-suggestions');
    if (!datalist) return;
    const ips = new Set();
    for (const room of rooms || []) {
        const ip = getRoomEffectiveIp(room);
        if (ip && ip !== '未命名' && ip !== '未命名主播') {
            ips.add(ip);
        }
    }
    const sorted = Array.from(ips).sort((a, b) => a.localeCompare(b, 'zh-CN'));
    datalist.innerHTML = sorted.map(ip => `<option value="${escapeHTML(ip)}"></option>`).join('');
}

function formatTargetPathPreview(ipValue, anchorValue, urlValue) {
    const ip = (ipValue || '').trim() || (anchorValue || '').trim() || '<主播名>';
    const plat = getRoomPlatform({ url: urlValue || '' });
    const platFolder = (PLATFORM_BADGE_MAP[plat] && PLATFORM_BADGE_MAP[plat].label) || plat;
    const dateSuffix = currentFolderByTime ? 'YYYY-MM-DD/' : '';
    if (currentFolderLayout === 'platform_first') {
        return `保存目录预览：${plat}/${ip}/${dateSuffix}`;
    }
    return `保存目录预览：${ip}/${platFolder}/${dateSuffix}`;
}

function updateAddRoomPathPreview() {
    const el = document.getElementById('room-path-preview');
    if (!el) return;
    el.textContent = formatTargetPathPreview(
        document.getElementById('room-ip')?.value,
        document.getElementById('room-anchor')?.value,
        document.getElementById('room-url')?.value
    );
}

function updateEditRoomPathPreview() {
    const el = document.getElementById('edit-path-preview');
    if (!el) return;
    el.textContent = formatTargetPathPreview(
        document.getElementById('edit-ip')?.value,
        document.getElementById('edit-anchor')?.value,
        document.getElementById('edit-url')?.value
    );
}

function syncRoomPlatformFilterOptions(rooms) {
    const select = document.getElementById('room-platform-filter');
    if (!select) return;
    const prev = select.value || 'all';
    const counts = new Map();
    for (const room of rooms) {
        const plat = getRoomPlatform(room);
        counts.set(plat, (counts.get(plat) || 0) + 1);
    }
    const ordered = Array.from(counts.entries()).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0], 'zh-CN'));
    const options = [`<option value="all">全部平台 (${rooms.length})</option>`];
    for (const [plat, count] of ordered) {
        options.push(`<option value="${escapeHTML(plat)}">${escapeHTML(plat)} (${count})</option>`);
    }
    select.innerHTML = options.join('');
    if (prev !== 'all' && counts.has(prev)) {
        select.value = prev;
    } else {
        select.value = 'all';
    }
}

function buildRoomRowHtml(room, showPlatformCol, showIpTag = false) {
    const plat = getRoomPlatform(room);
    const platFolder = getRoomPlatformFolder(room);
    const effectiveIp = getRoomEffectiveIp(room);
    const liveInfo = cachedLiveByUrl.get(room.url);
    const health = room.health || null;
    const errCount = (!room.commented && health) ? Number(health.consecutive_errors || 0) : 0;
    let statusHtml = room.commented
        ? '<span class="pill">已暂停</span>'
        : '<span class="pill" style="background:rgba(74,222,128,0.15);color:var(--success);">监控中</span>';
    if (liveInfo) {
        const rate = liveInfo.bitrate ? ` · ${escapeHTML(liveInfo.bitrate)}` : '';
        statusHtml = `<span class="pill pill-live">● 录制中${rate}</span>`;
    } else if (errCount > 0) {
        const errHint = escapeHTML(health.last_error || '检测异常');
        statusHtml = `<span class="pill pill-error" title="${errHint}">异常 (${errCount}次)</span>`;
    }
    let healthSub = '';
    if (health && health.last_checked_at && !room.commented) {
        const rel = formatRelativeTime(health.last_checked_at);
        const errLine = errCount > 0 && health.last_error
            ? ` · ${escapeHTML(health.last_error.slice(0, 36))}`
            : '';
        healthSub = `<div class="muted" title="最近检测：${escapeHTML(health.last_checked_at)}">检测: ${escapeHTML(rel)}${errLine}</div>`;
    }
    const checkedAttr = selectedRooms.has(room.url) ? 'checked' : '';
    const checkBtnHtml = !room.commented
        ? `<button class="btn-check" data-url="${escapeHTML(room.url)}" data-anchor="${escapeHTML(room.anchor || '未命名')}">检测</button>`
        : '';
    const targetDir = currentFolderLayout === 'platform_first'
        ? `${plat}/${effectiveIp}/`
        : `${effectiveIp}/${platFolder}/`;
    const ipSubHtml = showIpTag && room.ip
        ? `<span class="ip-badge" style="margin-left:6px;">IP: ${escapeHTML(room.ip)}</span>`
        : '';
    return `
        <tr>
            ${batchMode ? `<td><input type="checkbox" class="checkbox room-checkbox" data-url="${escapeHTML(room.url)}" ${checkedAttr}></td>` : ''}
            ${showPlatformCol ? `<td>${renderPlatformBadge(plat)}</td>` : ''}
            <td>
                <div>${escapeHTML(room.anchor || '未命名')}${ipSubHtml}</div>
                <div class="path-chip" title="录播归档目录">${escapeHTML(targetDir)}</div>
            </td>
            <td>${escapeHTML(room.quality)}</td>
            <td><div>${statusHtml}</div>${healthSub}</td>
            <td>${externalLink(room.url, '打开')}</td>
            <td>
                <div class="action-buttons">
                    ${checkBtnHtml}
                    <button class="btn-toggle" data-url="${escapeHTML(room.url)}" data-anchor="${escapeHTML(room.anchor || '未命名')}" data-commented="${room.commented}">
                        ${room.commented ? '恢复' : '暂停'}
                    </button>
                    <button class="btn-edit" data-url="${escapeHTML(room.url)}" data-anchor="${escapeHTML(room.anchor || '未命名')}" data-ip="${escapeHTML(room.ip || '')}" data-quality="${escapeHTML(room.quality)}">编辑</button>
                    <button class="btn-delete" data-url="${escapeHTML(room.url)}" data-anchor="${escapeHTML(room.anchor || '未命名')}">删除</button>
                </div>
            </td>
        </tr>
    `;
}

function renderRooms(rooms) {
    cachedRooms = Array.isArray(rooms) ? rooms : [];
    syncRoomPlatformFilterOptions(cachedRooms);
    syncIpSuggestions(cachedRooms);
    if (!cachedRooms.length) {
        selectedRooms.clear();
        roomsContainer.innerHTML = '<p>尚未配置直播间。</p>';
        document.getElementById('selected-count').textContent = '';
        return;
    }

    // 清理已不存在的旧勾选，但保留仍在列表中的勾选（避免每 10 秒刷新丢失）
    const validUrls = new Set(cachedRooms.map(r => r.url));
    for (const u of Array.from(selectedRooms)) {
        if (!validUrls.has(u)) selectedRooms.delete(u);
    }

    const keyword = (document.getElementById('room-search')?.value || '').trim().toLowerCase();
    const platformFilter = document.getElementById('room-platform-filter')?.value || 'all';
    const statusFilter = document.getElementById('room-status-filter')?.value || 'all';
    const groupMode = document.getElementById('room-group-mode')?.value || 'ip';

    const filtered = cachedRooms.filter(room => {
        const plat = getRoomPlatform(room);
        const platFolder = getRoomPlatformFolder(room);
        const effectiveIp = getRoomEffectiveIp(room);
        const isRecording = cachedLiveByUrl.has(room.url);
        const hasError = !room.commented && room.health && Number(room.health.consecutive_errors || 0) > 0;
        if (platformFilter !== 'all' && plat !== platformFilter) return false;
        if (statusFilter === 'recording' && !isRecording) return false;
        if (statusFilter === 'active' && room.commented) return false;
        if (statusFilter === 'paused' && !room.commented) return false;
        if (statusFilter === 'error' && !hasError) return false;
        if (keyword) {
            const hay = `${room.anchor || ''} ${room.ip || ''} ${effectiveIp} ${plat} ${platFolder} ${room.url || ''} ${room.quality || ''}`.toLowerCase();
            if (!hay.includes(keyword)) return false;
        }
        return true;
    });

    if (!filtered.length) {
        roomsContainer.innerHTML = '<p class="muted">没有符合当前筛选条件的直播间。</p>';
        updateSelectedCountText();
        return;
    }

    if (groupMode === 'ip') {
        const groups = new Map();
        for (const room of filtered) {
            const ipKey = getRoomEffectiveIp(room);
            if (!groups.has(ipKey)) groups.set(ipKey, []);
            groups.get(ipKey).push(room);
        }
        const sortedGroups = Array.from(groups.entries()).sort(
            (a, b) => b[1].length - a[1].length || a[0].localeCompare(b[0], 'zh-CN')
        );
        roomsContainer.innerHTML = sortedGroups.map(([ipName, items]) => {
            const activeCnt = items.filter(r => !r.commented).length;
            const liveCnt = items.filter(r => cachedLiveByUrl.has(r.url)).length;
            const pausedCnt = items.length - activeCnt;
            const platBadges = Array.from(new Set(items.map(r => getRoomPlatform(r))))
                .map(p => renderPlatformBadge(p))
                .join('');
            const metaParts = [`共 ${items.length} 个账号`];
            if (liveCnt > 0) metaParts.push(`录制中 ${liveCnt}`);
            if (activeCnt > 0) metaParts.push(`监控中 ${activeCnt}`);
            if (pausedCnt > 0) metaParts.push(`已暂停 ${pausedCnt}`);
            const rows = items.map(room => buildRoomRowHtml(room, true, false)).join('');
            return `
                <div class="platform-group">
                    <div class="platform-group-header">
                        <div class="platform-group-title">
                            <span class="ip-badge">📁 ${escapeHTML(ipName)}/</span>
                            ${platBadges}
                        </div>
                        <div class="platform-group-meta">${escapeHTML(metaParts.join(' · '))}</div>
                    </div>
                    <div class="table-scroll">
                        <table>
                            <thead>
                                <tr>
                                    ${batchMode ? '<th style="width:40px;"></th>' : ''}
                                    <th>平台</th>
                                    <th>主播 / 归档目录</th>
                                    <th>画质</th>
                                    <th>状态</th>
                                    <th>链接</th>
                                    <th>操作</th>
                                </tr>
                            </thead>
                            <tbody>${rows}</tbody>
                        </table>
                    </div>
                </div>
            `;
        }).join('');
    } else if (groupMode === 'platform') {
        const groups = new Map();
        for (const room of filtered) {
            const plat = getRoomPlatform(room);
            if (!groups.has(plat)) groups.set(plat, []);
            groups.get(plat).push(room);
        }
        const sortedGroups = Array.from(groups.entries()).sort(
            (a, b) => b[1].length - a[1].length || a[0].localeCompare(b[0], 'zh-CN')
        );
        roomsContainer.innerHTML = sortedGroups.map(([plat, items]) => {
            const activeCnt = items.filter(r => !r.commented).length;
            const liveCnt = items.filter(r => cachedLiveByUrl.has(r.url)).length;
            const pausedCnt = items.length - activeCnt;
            const metaParts = [`共 ${items.length} 间`];
            if (liveCnt > 0) metaParts.push(`录制中 ${liveCnt}`);
            if (activeCnt > 0) metaParts.push(`监控中 ${activeCnt}`);
            if (pausedCnt > 0) metaParts.push(`已暂停 ${pausedCnt}`);
            const rows = items.map(room => buildRoomRowHtml(room, false, true)).join('');
            return `
                <div class="platform-group">
                    <div class="platform-group-header">
                        <div class="platform-group-title">
                            ${renderPlatformBadge(plat)}
                            <span>${escapeHTML(plat)}</span>
                        </div>
                        <div class="platform-group-meta">${escapeHTML(metaParts.join(' · '))}</div>
                    </div>
                    <div class="table-scroll">
                        <table>
                            <thead>
                                <tr>
                                    ${batchMode ? '<th style="width:40px;"></th>' : ''}
                                    <th>主播 / 归档目录</th>
                                    <th>画质</th>
                                    <th>状态</th>
                                    <th>链接</th>
                                    <th>操作</th>
                                </tr>
                            </thead>
                            <tbody>${rows}</tbody>
                        </table>
                    </div>
                </div>
            `;
        }).join('');
    } else {
        const rows = filtered.map(room => buildRoomRowHtml(room, true, true)).join('');
        roomsContainer.innerHTML = `
            <div class="table-scroll">
                <table>
                    <thead>
                        <tr>
                            ${batchMode ? '<th style="width:40px;"></th>' : ''}
                            <th>平台</th>
                            <th>主播 / 归档目录</th>
                            <th>画质</th>
                            <th>状态</th>
                            <th>链接</th>
                            <th>操作</th>
                        </tr>
                    </thead>
                    <tbody>${rows}</tbody>
                </table>
            </div>
        `;
    }

    roomsContainer.querySelectorAll('.btn-check').forEach(btn => btn.addEventListener('click', handleCheckNow));
    roomsContainer.querySelectorAll('.btn-delete').forEach(btn => btn.addEventListener('click', handleDelete));
    roomsContainer.querySelectorAll('.btn-toggle').forEach(btn => btn.addEventListener('click', handleToggle));
    roomsContainer.querySelectorAll('.btn-edit').forEach(btn => btn.addEventListener('click', handleEdit));
    roomsContainer.querySelectorAll('.room-checkbox').forEach(cb => cb.addEventListener('change', handleRoomCheckboxChange));
    updateSelectedCountText();
}

async function handleCheckNow(event) {
    const btn = event.currentTarget;
    const url = btn.dataset.url;
    const anchor = btn.dataset.anchor;
    btn.disabled = true;
    btn.textContent = '触发中...';
    try {
        await fetchJSON('/api/rooms/check_now', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url })
        });
        setAlert(`已触发「${anchor}」立即重新检测 🔄`);
        setTimeout(() => refreshAll(), 1800);
    } catch (error) {
        setAlert(`立即检测失败: ${error.message}`, 'error');
    } finally {
        btn.disabled = false;
        btn.textContent = '检测';
    }
}

function renderConfig(config) {
    const sections = Object.entries(config).map(([section, values]) => {
        const secretPattern = /cookie|token|password|passwd|secret|key|sendkey|webhook|推送接口链接|密码|令牌|授权/i;
        const rows = Object.entries(values)
            .filter(([key]) => !secretPattern.test(key))
            .map(([key, value]) => `<div><strong>${escapeHTML(key)}</strong>: ${escapeHTML(value)}</div>`)
            .join('');
        if (!rows) return '';
        return `
            <details class="accordion">
                <summary>${escapeHTML(section)}</summary>
                <div>${rows}</div>
            </details>
        `;
    }).join('');
    configContainer.innerHTML = sections || '<p>未读取到可展示的配置内容。</p>';
}

const NAS_FILE_STATES = new Map([
    ['queued', '待归档'], ['publishing', '归档中'], ['archived', '已归档'],
    ['invalid', '文件校验失败'], ['error', '归档失败']
]);
const NAS_TARGET_STATES = new Map([
    ['pending', '待上传'], ['uploading', '上传中'], ['done', '上传完成'], ['failed', '上传失败']
]);

function renderArchiveState(item) {
    if (!item) return '—';
    const uploads = externalSync ? '' : Object.entries(item.targets || {}).map(([target, state]) => `
        <div class="muted">${escapeHTML(target)} · ${NAS_TARGET_STATES.get(state) || '状态未知'}</div>
    `).join('');
    const localOnly = item.state === 'archived' ? `<div class="muted">${externalSync ? '本地归档' : '仅 NAS'}</div>` : '';
    return `<span class="pill">${NAS_FILE_STATES.get(item.state) || '状态未知'}</span>${uploads || localOnly}`;
}

function renderRecordings(recordings, archive) {
    cachedRecordings = Array.isArray(recordings) ? recordings : [];
    cachedArchiveStatus = archive || null;
    const items = (cachedArchiveStatus && cachedArchiveStatus.items) || [];
    const archiveByPath = new Map(items.map(item => [item.path, item]));
    const readyPaths = new Set(cachedRecordings.map(rec => rec.path));
    const history = cachedRecordings.map(rec => ({ ...rec, playable: true, archive: archiveByPath.get(rec.path) }));
    for (const item of items) {
        if (readyPaths.has(item.path)) continue;
        history.push({
            anchor: item.anchor, platform: item.platform, filename: item.name,
            modified: item.recorded_at, playable: false, archive: item
        });
    }

    const keyword = (document.getElementById('rec-search')?.value || '').trim().toLowerCase();
    const extFilter = (document.getElementById('rec-ext-filter')?.value || 'all').toLowerCase();
    const pageSize = Math.max(10, Number(document.getElementById('rec-page-size')?.value || 20));

    const filtered = history.filter(rec => {
        const ext = (rec.extension || (rec.filename && rec.filename.includes('.') ? rec.filename.split('.').pop() : '') || '').toLowerCase();
        if (extFilter === 'audio' && !['m4a', 'mp3'].includes(ext)) return false;
        if (extFilter !== 'all' && extFilter !== 'audio' && ext !== extFilter) return false;
        if (keyword) {
            const hay = `${rec.ip || ''} ${rec.anchor || ''} ${rec.platform || ''} ${rec.filename || ''} ${rec.path || ''}`.toLowerCase();
            if (!hay.includes(keyword)) return false;
        }
        return true;
    });

    document.getElementById('recordings-count').textContent = cachedRecordings.length
        ? (filtered.length !== history.length
            ? `筛选出 ${filtered.length} / 共 ${history.length} 条记录`
            : `共 ${cachedRecordings.length} 个录制文件`)
        : '';

    if (!filtered.length) {
        recordingsContainer.innerHTML = history.length
            ? '<p class="muted">没有符合筛选条件的录制文件。</p>'
            : '<p>暂无录制历史。</p>';
        recordingsPagination.style.display = 'none';
        return;
    }

    const totalPages = Math.max(1, Math.ceil(filtered.length / pageSize));
    if (recordingsPage > totalPages) recordingsPage = totalPages;
    if (recordingsPage < 1) recordingsPage = 1;
    const startIdx = (recordingsPage - 1) * pageSize;
    const pageItems = filtered.slice(startIdx, startIdx + pageSize);

    const rows = pageItems.map(rec => {
        const ext = (rec.extension || (rec.filename && rec.filename.includes('.') ? rec.filename.split('.').pop() : '') || '').toLowerCase();
        const encodedPath = rec.playable ? encodeMediaPath(rec.path) : '';
        const isVideoThumb = rec.playable && ['ts', 'mp4', 'flv', 'mkv'].includes(ext);
        const thumbHtml = isVideoThumb
            ? `<div class="thumb-wrap btn-play" data-path="${escapeHTML(rec.path)}" data-filename="${escapeHTML(rec.filename)}" data-ext="${escapeHTML(ext)}" title="点击播放">
                   <img class="rec-thumb" loading="lazy" src="/api/video/thumb/${escapeHTML(encodedPath)}" alt="" onerror="this.style.display='none';this.nextElementSibling.style.display='inline';">
                   <span class="thumb-fallback" style="display:none;">🎬</span>
                   <span class="thumb-play-overlay">▶</span>
               </div>`
            : `<div class="thumb-wrap" style="cursor:default;"><span class="thumb-fallback">${rec.playable ? '🎵' : '—'}</span></div>`;
        const actionsHtml = rec.playable
            ? `<button class="btn-play" data-path="${escapeHTML(rec.path)}" data-filename="${escapeHTML(rec.filename)}" data-ext="${escapeHTML(ext)}">▶ 播放</button>` +
              `<a class="btn-download" href="/api/video/${escapeHTML(encodedPath)}?download=1" download="${escapeHTML(rec.filename)}">⬇ 下载</a>` +
              `<button class="btn-delete btn-rec-delete" data-path="${escapeHTML(rec.path)}" data-filename="${escapeHTML(rec.filename)}">删除</button>`
            : '—';
        const extBadge = ext ? `<span class="ext-badge">${escapeHTML(ext)}</span>` : '';
        const metaChips = [];
        if (rec.playable) {
            metaChips.push(`<span class="meta-chip">${escapeHTML(rec.size_mb)} MB</span>`);
            if (rec.probed) {
                if (rec.media_valid === false) {
                    metaChips.push(`<span class="pill pill-warn">⚠ 异常/空片</span>`);
                } else {
                    if (rec.duration_text) metaChips.push(`<span class="meta-chip">⏱ ${escapeHTML(rec.duration_text)}</span>`);
                    if (rec.resolution) metaChips.push(`<span class="meta-chip">${escapeHTML(rec.resolution)}</span>`);
                }
            }
        }
        const dirPath = rec.path && rec.path.includes('/') ? rec.path.slice(0, rec.path.lastIndexOf('/') + 1) : '';
        return `
        <tr>
            <td class="thumb-cell">${thumbHtml}</td>
            <td>
                <div>${escapeHTML(rec.ip || rec.anchor)}</div>
                <div style="margin-top:3px;">${renderPlatformBadge(rec.platform)}</div>
            </td>
            <td>
                <div>${extBadge}${escapeHTML(rec.filename)}</div>
                ${dirPath ? `<div class="path-chip">${escapeHTML(dirPath)}</div>` : ''}
                ${metaChips.length ? `<div class="meta-badges">${metaChips.join('')}</div>` : ''}
            </td>
            <td>${rec.modified ? new Date(rec.modified.replace(' ', 'T')).toLocaleString('zh-CN') : '—'}</td>
            ${nasEnabled ? `<td>${renderArchiveState(rec.archive)}</td>` : ''}
            <td><div class="action-buttons">${actionsHtml}</div></td>
        </tr>
    `;}).join('');

    recordingsContainer.innerHTML = `
        <table>
            <thead>
                <tr>
                    <th class="thumb-cell">封面</th>
                    <th>IP / 主播</th>
                    <th>文件名</th>
                    <th>录制时间</th>
                    ${nasEnabled ? `<th>${externalSync ? '归档状态' : '归档与上传'}</th>` : ''}
                    <th>操作</th>
                </tr>
            </thead>
            <tbody>${rows}</tbody>
        </table>
    `;

    recordingsContainer.querySelectorAll('.btn-play').forEach(btn => {
        btn.addEventListener('click', handlePlay);
    });
    recordingsContainer.querySelectorAll('.btn-rec-delete').forEach(btn => {
        btn.addEventListener('click', handleDeleteRecording);
    });

    if (totalPages > 1) {
        recordingsPagination.style.display = 'flex';
        recordingsPagination.innerHTML = `
            <button type="button" id="rec-prev-page" ${recordingsPage <= 1 ? 'disabled' : ''}>上一页</button>
            <span>第 ${recordingsPage} / ${totalPages} 页（共 ${filtered.length} 条）</span>
            <button type="button" id="rec-next-page" ${recordingsPage >= totalPages ? 'disabled' : ''}>下一页</button>
        `;
        document.getElementById('rec-prev-page').addEventListener('click', () => {
            if (recordingsPage > 1) {
                recordingsPage--;
                renderRecordings(cachedRecordings, cachedArchiveStatus);
            }
        });
        document.getElementById('rec-next-page').addEventListener('click', () => {
            if (recordingsPage < totalPages) {
                recordingsPage++;
                renderRecordings(cachedRecordings, cachedArchiveStatus);
            }
        });
    } else {
        recordingsPagination.style.display = 'none';
    }
}

async function handleDeleteRecording(event) {
    const btn = event.currentTarget;
    const relPath = btn.dataset.path;
    const filename = btn.dataset.filename;
    if (!confirm(`确定要永久删除录制文件吗？\n\n${filename}\n\n此操作不可恢复！`)) {
        return;
    }
    btn.disabled = true;
    btn.textContent = '删除中...';
    try {
        await fetchJSON('/api/recordings', {
            method: 'DELETE',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ path: relPath })
        });
        setAlert(`已删除录制文件「${filename}」✅`, 'success', recordingsAlert);
        await loadRecordings();
    } catch (error) {
        setAlert(`删除失败: ${error.message}`, 'error', recordingsAlert);
        btn.disabled = false;
        btn.textContent = '删除';
    }
}

async function loadLogs() {
    const reqId = ++logsRequestId;
    const fileKey = document.getElementById('log-file-select')?.value || 'streamget';
    const level = document.getElementById('log-level-select')?.value || 'ALL';
    const keyword = (document.getElementById('log-keyword')?.value || '').trim();
    const lines = document.getElementById('log-lines-select')?.value || '200';
    const qs = new URLSearchParams({ file: fileKey, level, q: keyword, lines });
    try {
        const data = await fetchJSON(`/api/logs?${qs.toString()}`);
        if (reqId !== logsRequestId) return;
        const logLines = data.lines || [];
        logsMeta.textContent = `匹配 ${data.total_matched || 0} 行 · 更新于 ${new Date(data.updated_at).toLocaleTimeString()}`;
        if (!logLines.length) {
            logsOutput.innerHTML = '<span class="muted">暂无匹配的日志记录。</span>';
            return;
        }
        const html = logLines.map(line => {
            const upper = line.toUpperCase();
            let cls = 'log-line-debug';
            if (upper.includes('| ERROR') || upper.includes('| CRITICAL')) cls = 'log-line-error';
            else if (upper.includes('| WARNING')) cls = 'log-line-warn';
            else if (upper.includes('| INFO')) cls = 'log-line-info';
            return `<div class="${cls}">${escapeHTML(line)}</div>`;
        }).join('');
        const autoFollow = document.getElementById('log-autofollow')?.checked;
        logsOutput.innerHTML = html;
        if (autoFollow) {
            logsOutput.scrollTop = logsOutput.scrollHeight;
        }
    } catch (error) {
        if (reqId !== logsRequestId) return;
        logsOutput.textContent = `日志加载失败：${error.message}`;
    }
}

function closeVideoPlayer() {
    videoPlayer.pause();
    videoPlayer.removeAttribute('src');
    videoPlayer.load();
    playerStatus.textContent = '';
    playerModal.classList.remove('show');
}

function handlePlay(event) {
    const btn = event.currentTarget;
    const path = btn.dataset.path;
    const filename = btn.dataset.filename;
    const ext = (btn.dataset.ext || '').toLowerCase();
    const encodedPath = encodeMediaPath(path);
    const useRemux = REMUX_EXTENSIONS.has(ext);
    const playUrl = useRemux ? `/api/video/stream/${encodedPath}` : `/api/video/${encodedPath}`;
    const downloadUrl = `/api/video/${encodedPath}?download=1`;

    document.getElementById('player-title').textContent = filename;
    playerDownloadLink.href = downloadUrl;
    playerDownloadLink.setAttribute('download', filename);
    playerStatus.textContent = useRemux
        ? `正在通过无损转封装流加载 ${ext.toUpperCase()} 视频...`
        : '正在加载视频...';

    videoPlayer.src = playUrl;
    playerModal.classList.add('show');
    videoPlayer.play().catch(err => {
        if (err && err.name === 'AbortError') return;
        console.error('播放失败:', err);
        playerStatus.textContent = '播放失败，可尝试点击下方「下载原文件」使用本地播放器观看。';
    });
}

videoPlayer.addEventListener('playing', () => {
    playerStatus.textContent = '';
});

videoPlayer.addEventListener('error', () => {
    if (!playerModal.classList.contains('show')) return;
    playerStatus.textContent = '视频加载失败，请检查文件完整性或点击「下载原文件」观看。';
});

const TAB_META = {
    monitor: {
        title: '监控总览',
        subtitle: '实时查看开播录制状态，按平台分组管理全部监控房间',
    },
    recordings: {
        title: '录播库',
        subtitle: '在线预览播放、按主播筛选、管理录播文件与自动清理策略',
    },
    credentials: {
        title: 'Cookie 与账号',
        subtitle: '支持抖音 / 快手 / B站网页一键扫码获取 Cookie，实时监控凭证健康',
    },
    settings: {
        title: '系统与推送设置',
        subtitle: '热更新录制参数、Server酱 Max 推送通知与 NAS 归档路径',
    },
    logs: {
        title: '运行日志',
        subtitle: '实时查看已脱敏的系统运行与流解析日志',
    },
};

function switchTab(tabName) {
    if (!TAB_META[tabName]) tabName = 'monitor';
    currentTab = tabName;

    // 更新侧边栏导航状态
    document.querySelectorAll('.nav-item').forEach(item => {
        if (item.dataset.tab === tabName) {
            item.classList.add('active');
        } else {
            item.classList.remove('active');
        }
    });

    // 更新顶部标题与副标题
    const titleEl = document.getElementById('page-title');
    const subEl = document.getElementById('page-subtitle');
    if (titleEl) titleEl.textContent = TAB_META[tabName].title;
    if (subEl) subEl.textContent = TAB_META[tabName].subtitle;

    // 更新主工作区视图
    document.querySelectorAll('.tab-content').forEach(content => {
        content.classList.remove('active');
    });
    const targetPanel = document.getElementById(`tab-${tabName}`);
    if (targetPanel) targetPanel.classList.add('active');

    if (tabName === 'recordings') {
        loadRecordings();
    } else if (tabName === 'logs') {
        loadLogs();
    }
}

const recordingsStatsEl = document.getElementById('recordings-stats');
const retentionForm = document.getElementById('retention-form');
const retentionAlert = document.getElementById('retention-alert');
const retentionPreviewBox = document.getElementById('retention-preview-box');
let retentionDirty = false;

function renderRecordingStats(stats) {
    if (!stats || !recordingsStatsEl) return;
    recordingsStatsEl.style.display = 'grid';
    const topAnchorsHtml = (stats.top_anchors || []).slice(0, 6).map(a =>
        `<button type="button" class="anchor-chip" data-anchor="${escapeHTML(a.anchor)}">${escapeHTML(a.anchor)} (${escapeHTML(a.count)} · ${escapeHTML(a.size_gb)}GB)</button>`
    ).join('') || '<span class="muted">暂无数据</span>';
    recordingsStatsEl.innerHTML = `
        <div class="stat-card">
            <div class="stat-label">录播总数</div>
            <div class="stat-value">${escapeHTML(stats.total_files)} 个</div>
            <div class="stat-sub">今日新增 ${escapeHTML(stats.today_count)} · 近 7 天 ${escapeHTML(stats.recent_7d_count)}</div>
        </div>
        <div class="stat-card">
            <div class="stat-label">媒体库占用</div>
            <div class="stat-value">${escapeHTML(stats.total_size_gb)} GB</div>
            <div class="stat-sub">近 7 天新增 ${escapeHTML(stats.recent_7d_gb)} GB</div>
        </div>
        <div class="stat-card">
            <div class="stat-label">已探测总时长</div>
            <div class="stat-value">${escapeHTML(stats.total_duration_hours)} 小时</div>
            <div class="stat-sub">已解析元数据 ${escapeHTML(stats.probed_count)} / ${escapeHTML(stats.total_files)}</div>
        </div>
        <div class="top-anchors-bar">
            <span>录播最多主播（点击筛选）：</span>
            ${topAnchorsHtml}
        </div>
    `;
    const recBadge = document.getElementById('nav-badge-rec');
    if (recBadge) {
        recBadge.textContent = String(stats.total_files || 0);
        recBadge.hidden = !(stats.total_files > 0);
    }
    recordingsStatsEl.querySelectorAll('.anchor-chip').forEach(btn => {
        btn.addEventListener('click', () => {
            const search = document.getElementById('rec-search');
            if (search) {
                search.value = btn.dataset.anchor || '';
                recordingsPage = 1;
                renderRecordings(cachedRecordings, cachedArchiveStatus);
            }
        });
    });
}

function renderRetentionPolicy(policy) {
    if (!policy || retentionDirty) return;
    document.getElementById('ret-enabled').checked = Boolean(policy.enabled);
    document.getElementById('ret-max-days').value = policy.max_days ?? 0;
    document.getElementById('ret-max-gb').value = policy.max_gb ?? 0;
    document.getElementById('ret-interval').value = policy.interval_minutes ?? 30;
}

function readRetentionDraftPayload() {
    return {
        enabled: document.getElementById('ret-enabled').checked,
        max_days: Number(document.getElementById('ret-max-days').value || 0),
        max_gb: Number(document.getElementById('ret-max-gb').value || 0),
        interval_minutes: Number(document.getElementById('ret-interval').value || 30)
    };
}

async function loadRecordings() {
    const request = ++recordingsRequest;
    const [recordings, archive, statsRes, retentionRes] = await Promise.allSettled([
        fetchJSON('/api/recordings'),
        nasEnabled ? fetchJSON('/api/nas/status') : null,
        fetchJSON('/api/stats'),
        fetchJSON('/api/retention')
    ]);
    if (request !== recordingsRequest) return;

    if (statsRes.status === 'fulfilled' && statsRes.value && statsRes.value.stats) {
        renderRecordingStats(statsRes.value.stats);
    }
    if (retentionRes.status === 'fulfilled' && retentionRes.value && retentionRes.value.policy) {
        renderRetentionPolicy(retentionRes.value.policy);
    }

    const status = archive.value;
    if (archive.status === 'rejected') {
        nasSummary.textContent = 'NAS 归档状态加载失败';
    } else if (status) {
        const label = status.enabled ? 'NAS' : 'NAS 归档未启动';
        nasSummary.textContent = externalSync
            ? `${label} · 成品 ${status.ready_count} · 本地归档，fnOS 负责同步`
            : `${label} · 成品 ${status.ready_count} · 待分发 ${status.pending_count} · 上传失败 ${status.failed_count}`;
    } else {
        nasSummary.textContent = '';
    }

    if (recordings.status === 'fulfilled') {
        const list = recordings.value.recordings || [];
        renderRecordings(list, status);
        // 若仍有文件正在后台 ffprobe 探测元数据，2 秒后自动补刷一次
        if (probeRetryTimer) {
            clearTimeout(probeRetryTimer);
            probeRetryTimer = null;
        }
        if (currentTab === 'recordings' && list.some(r => r.probed === false)) {
            probeRetryTimer = setTimeout(() => {
                if (currentTab === 'recordings' && !authRequired) loadRecordings();
            }, 2200);
        }
    } else {
        recordingsContainer.textContent = '录制历史加载失败，请稍后重试。';
    }
}

const WX_ROOM_STATES = new Map([
    ['pending', '等待检测'], ['offline', '未开播'], ['online', '直播中'],
    ['recording', '录制中'], ['downloading', '正在导入'], ['archived', '已归档'],
    ['disabled', '已暂停'], ['disconnected', '微信会话断开'], ['error', '检测或录制失败']
]);

function renderWxRooms(rooms) {
    if (!rooms.length) {
        wxRoomsContainer.innerHTML = '<p>尚未配置视频号。</p>';
        return;
    }
    const rows = rooms.map(room => `
        <tr>
            <td>
                <div>${escapeHTML(room.anchor || room.account)}</div>
                <div class="muted">${escapeHTML(room.account)}</div>
            </td>
            <td>${room.enabled ? '监控中' : '已暂停'}</td>
            <td><span class="pill">${WX_ROOM_STATES.get(room.status) || (room.error ? '检测或录制失败' : '等待检测')}</span></td>
            <td>
                <div class="action-buttons">
                    <button type="button" class="btn-toggle" data-account="${escapeHTML(room.account)}" data-enabled="${!room.enabled}">
                        ${room.enabled ? '暂停' : '恢复'}
                    </button>
                    <button type="button" class="btn-delete" data-account="${escapeHTML(room.account)}">删除</button>
                </div>
            </td>
        </tr>
    `).join('');
    wxRoomsContainer.innerHTML = `
        <table>
            <thead><tr><th>主播</th><th>监控</th><th>会话与录制状态</th><th>操作</th></tr></thead>
            <tbody>${rows}</tbody>
        </table>
    `;
}

async function refreshWxRooms() {
    const request = ++wxRoomRequest;
    try {
        const data = await fetchJSON('/api/wx/rooms');
        if (request === wxRoomRequest) renderWxRooms(data.rooms || []);
    } catch {
        if (request === wxRoomRequest) wxRoomsContainer.textContent = '视频号列表加载失败，请稍后重试。';
    }
}

async function updateWxRooms(path, method, payload, message) {
    if (wxMutationPending) return false;
    wxMutationPending = true;
    try {
        await fetchJSON(path, {
            method,
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        setAlert(message, 'success', wxAlert);
        await refreshWxRooms();
        return true;
    } catch (error) {
        setAlert(error.message, 'error', wxAlert);
        return false;
    } finally {
        wxMutationPending = false;
    }
}

function setAlert(message, type = 'success', container = formAlert) {
    const alert = document.createElement('div');
    alert.className = `alert ${type}`;
    alert.textContent = message;
    container.replaceChildren(alert);
    setTimeout(() => alert.remove(), 4000);
}

function escapeHTML(value) {
    const entities = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
    return String(value ?? '').replace(/[&<>"']/g, char => entities[char]);
}

function externalLink(url, label) {
    try {
        const link = new URL(url);
        if (['http:', 'https:'].includes(link.protocol) && !link.username && !link.password) {
            return `<a href="${escapeHTML(link.href)}" target="_blank" rel="noopener noreferrer" style="color:var(--accent);">${label}</a>`;
        }
    } catch {
        // 直播间地址缺失或格式错误时只显示占位符。
    }
    return '—';
}

function formatDuration(seconds) {
    seconds = Math.max(0, Number(seconds) || 0);
    const h = Math.floor(seconds / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    const s = seconds % 60;
    return [h, m, s].map(n => String(n).padStart(2, '0')).join(':');
}

async function refreshAll() {
    if (authRequired) return;
    try {
        const [status, live, rooms, config, cookiesHealth, basicSettings] = await Promise.all([
            fetchJSON('/api/status'),
            fetchJSON('/api/live'),
            fetchJSON('/api/rooms'),
            fetchJSON('/api/config'),
            fetchJSON('/api/cookies/health'),
            fetchJSON('/api/settings/basic')
        ]);
        const timeStr = new Date(status.timestamp).toLocaleTimeString();
        const schedMode = status.poll_schedule && status.poll_schedule.mode;
        const modeTag = schedMode === 'quiet'
            ? '休眠中'
            : (schedMode === 'peak' ? '高峰探测' : '运行正常');
        statusLabel.textContent = status.disk_paused
            ? `磁盘不足暂停 · ${timeStr}`
            : `${modeTag} · ${timeStr}`;
        if (diskWarningBadge) {
            diskWarningBadge.style.display = status.disk_paused ? 'inline-flex' : 'none';
        }
        const statusPulse = document.getElementById('status-pulse');
        if (statusPulse) {
            statusPulse.style.background = status.disk_paused ? 'var(--od-danger-text)' : 'var(--od-success-text)';
        }
        logoutButton.style.display = status.auth_enabled ? 'inline-flex' : 'none';
        renderDiskMeter(status);
        const liveList = live.live || [];
        const roomList = rooms.rooms || [];
        cachedLiveByUrl = new Map(liveList.filter(i => i.live_url).map(i => [i.live_url, i]));

        // 更新顶部 KPI 卡片与侧边栏计数角标
        const kpiLive = document.getElementById('kpi-live-count');
        const kpiLiveSub = document.getElementById('kpi-live-sub');
        if (kpiLive) kpiLive.textContent = String(liveList.length);
        if (kpiLiveSub) {
            kpiLiveSub.textContent = liveList.length > 0
                ? `${liveList.map(i => i.anchor || '直播中').slice(0, 2).join('、')}`
                : '当前暂无直播写入';
        }
        const activeRoomsCount = roomList.filter(r => !r.commented).length;
        const errorRoomsCount = roomList.filter(r => !r.commented && r.health && Number(r.health.consecutive_errors || 0) > 0).length;
        const kpiRooms = document.getElementById('kpi-rooms-count');
        const kpiRoomsSub = document.getElementById('kpi-rooms-sub');
        if (kpiRooms) kpiRooms.textContent = `${activeRoomsCount} / ${roomList.length}`;
        if (kpiRoomsSub) {
            kpiRoomsSub.textContent = errorRoomsCount > 0
                ? `${errorRoomsCount} 间检测异常 · 同平台错峰中`
                : `全部监控正常 · 同平台错峰中`;
        }
        const navRoomsBadge = document.getElementById('nav-badge-rooms');
        if (navRoomsBadge) {
            navRoomsBadge.textContent = String(roomList.length);
            navRoomsBadge.hidden = roomList.length === 0;
        }
        const cookieEntries = Object.values(cookiesHealth.cookies || {});
        const okCookies = cookieEntries.filter(c => c.state === 'ok').length;
        const alertCookies = Number(status.cookie_alerts || 0);
        const kpiCred = document.getElementById('kpi-cred-status');
        const kpiCredSub = document.getElementById('kpi-cred-sub');
        if (kpiCred) {
            if (alertCookies > 0) {
                kpiCred.textContent = `${alertCookies} 项告警`;
                kpiCred.style.color = 'var(--od-warning-text)';
            } else if (cookieEntries.length > 0) {
                kpiCred.textContent = `${okCookies}/${cookieEntries.length} 正常`;
                kpiCred.style.color = 'var(--od-success-text)';
            } else {
                kpiCred.textContent = '未配置';
                kpiCred.style.color = 'var(--od-text-secondary)';
            }
        }
        if (kpiCredSub) {
            kpiCredSub.textContent = alertCookies > 0 ? '点击前往扫码或更新凭证' : '支持抖音/快手/B站扫码获取';
        }
        const navCredBadge = document.getElementById('nav-badge-cred');
        if (navCredBadge) {
            navCredBadge.textContent = String(alertCookies);
            navCredBadge.hidden = alertCookies <= 0;
        }
        const kpiDisk = document.getElementById('kpi-disk-free');
        const kpiDiskSub = document.getElementById('kpi-disk-sub');
        if (kpiDisk && typeof status.disk_free_gb === 'number' && status.disk_free_gb >= 0) {
            kpiDisk.textContent = `${status.disk_free_gb} GB`;
            if (kpiDiskSub && typeof status.disk_used_percent === 'number') {
                kpiDiskSub.textContent = status.disk_paused
                    ? '空间不足，已自动暂停新录播'
                    : `已用 ${status.disk_used_percent}% · 共 ${status.disk_total_gb} GB`;
            }
        }

        renderLive(liveList);
        renderRooms(roomList);
        renderCookieHealth(cookiesHealth.cookies || {}, cookiesHealth.platforms || [], cookiesHealth.qr_platforms || []);
        renderBasicSettings(basicSettings.settings || null);
        renderConfig(config.config || {});
        nasEnabled = Boolean(status.nas_enabled);
        nasSettingsSection.hidden = !status.nas_settings_available;
        document.getElementById('config-section').hidden = Boolean(status.nas_settings_available);
        if (status.nas_settings_available && !nasReconnecting) await refreshNasSettings();
        wxSection.hidden = !status.wx_enabled;
        if (status.wx_enabled && !wxMutationPending) refreshWxRooms();
        if (currentTab === 'recordings') loadRecordings();
    } catch (error) {
        console.error(error);
        if (!authRequired) {
            statusLabel.textContent = '加载失败，请检查服务是否运行';
        }
    }
}

async function handleDelete(event) {
    const btn = event.target;
    const url = btn.dataset.url;
    const anchor = btn.dataset.anchor;

    if (!confirm(`确定要删除主播"${anchor}"的监控吗？\n\n直播间地址: ${url}`)) {
        return;
    }

    try {
        btn.disabled = true;
        btn.textContent = '删除中...';

        await fetchJSON('/api/rooms', {
            method: 'DELETE',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url: url })
        });

        setAlert(`已删除主播"${anchor}"的监控 ✅`);
        await refreshAll();
    } catch (error) {
        setAlert(`删除失败: ${error.message}`, 'error');
        btn.disabled = false;
        btn.textContent = '删除';
    }
}

async function handleToggle(event) {
    const btn = event.target;
    const url = btn.dataset.url;
    const anchor = btn.dataset.anchor;
    const isCommented = btn.dataset.commented === 'true';
    const action = isCommented ? '恢复' : '暂停';

    try {
        btn.disabled = true;
        btn.textContent = `${action}中...`;

        const result = await fetchJSON('/api/rooms/toggle', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url: url })
        });

        setAlert(`已${action}主播"${anchor}"的监控 ✅`);
        await refreshAll();
    } catch (error) {
        setAlert(`${action}失败: ${error.message}`, 'error');
        btn.disabled = false;
        btn.textContent = isCommented ? '恢复' : '暂停';
    }
}

function handleEdit(event) {
    const btn = event.target;
    const url = btn.dataset.url;
    const anchor = btn.dataset.anchor;
    const ip = btn.dataset.ip || '';
    const quality = btn.dataset.quality;

    document.getElementById('edit-url').value = url;
    document.getElementById('edit-anchor').value = anchor;
    const editIpEl = document.getElementById('edit-ip');
    if (editIpEl) editIpEl.value = ip;
    document.getElementById('edit-quality').value = quality;
    editAlert.innerHTML = '';
    updateEditRoomPathPreview();
    editModal.classList.add('show');
}

function updateSelectedCountText() {
    const count = selectedRooms.size;
    document.getElementById('selected-count').textContent = count > 0 ? `已选择 ${count} 个` : '';
    const checkboxes = Array.from(document.querySelectorAll('.room-checkbox'));
    const allChecked = checkboxes.length > 0 && checkboxes.every(cb => cb.checked);
    document.getElementById('select-all-btn').textContent = allChecked ? '取消全选' : '全选';
}

function handleRoomCheckboxChange(event) {
    const cb = event.target;
    if (cb.checked) {
        selectedRooms.add(cb.dataset.url);
    } else {
        selectedRooms.delete(cb.dataset.url);
    }
    updateSelectedCountText();
}

function setBatchButtonsVisible(visible) {
    const display = visible ? 'inline-block' : 'none';
    document.getElementById('batch-delete-btn').style.display = display;
    document.getElementById('batch-pause-btn').style.display = display;
    document.getElementById('batch-resume-btn').style.display = display;
    document.getElementById('select-all-btn').style.display = display;
    document.getElementById('toggle-select-btn').textContent = visible ? '取消批量' : '批量操作';
}

function toggleBatchMode() {
    batchMode = !batchMode;
    selectedRooms.clear();
    setBatchButtonsVisible(batchMode);
    document.getElementById('selected-count').textContent = '';
    renderRooms(cachedRooms);
}

function selectAll() {
    const checkboxes = Array.from(document.querySelectorAll('.room-checkbox'));
    const allChecked = checkboxes.length > 0 && checkboxes.every(cb => cb.checked);
    checkboxes.forEach(cb => {
        cb.checked = !allChecked;
        if (cb.checked) selectedRooms.add(cb.dataset.url);
        else selectedRooms.delete(cb.dataset.url);
    });
    updateSelectedCountText();
}

async function batchToggle(action) {
    if (selectedRooms.size === 0) {
        setAlert(`请先选择要${action === 'pause' ? '暂停' : '恢复'}的直播间`, 'error');
        return;
    }
    const label = action === 'pause' ? '暂停' : '恢复';
    const btn = document.getElementById(action === 'pause' ? 'batch-pause-btn' : 'batch-resume-btn');
    btn.disabled = true;
    btn.textContent = `${label}中...`;
    try {
        const data = await fetchJSON('/api/rooms/batch/toggle', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ urls: Array.from(selectedRooms), action })
        });
        setAlert(`已批量${label} ${data.result.updated_count} 个直播间 ✅`);
        selectedRooms.clear();
        batchMode = false;
        setBatchButtonsVisible(false);
        await refreshAll();
    } catch (error) {
        setAlert(`批量${label}失败: ${error.message}`, 'error');
    } finally {
        btn.disabled = false;
        btn.textContent = `批量${label}`;
    }
}

async function batchDelete() {
    if (selectedRooms.size === 0) {
        setAlert('请先选择要删除的直播间', 'error');
        return;
    }

    if (!confirm(`确定要删除选中的 ${selectedRooms.size} 个直播间吗？`)) {
        return;
    }

    const btn = document.getElementById('batch-delete-btn');
    try {
        btn.disabled = true;
        btn.textContent = '删除中...';

        await fetchJSON('/api/rooms/batch', {
            method: 'DELETE',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ urls: Array.from(selectedRooms) })
        });

        setAlert(`已批量删除 ${selectedRooms.size} 个直播间 ✅`);
        selectedRooms.clear();
        batchMode = false;
        setBatchButtonsVisible(false);
        await refreshAll();
    } catch (error) {
        setAlert(`批量删除失败: ${error.message}`, 'error');
    } finally {
        btn.disabled = false;
        btn.textContent = '批量删除';
    }
}

wxForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    const account = document.getElementById('wx-account').value.trim();
    const anchor = document.getElementById('wx-anchor').value.trim();
    const button = wxForm.querySelector('button[type="submit"]');
    button.disabled = true;
    try {
        if (await updateWxRooms('/api/wx/rooms', 'POST', { account, anchor }, '已添加视频号监控')) {
            wxForm.reset();
        }
    } finally {
        button.disabled = false;
    }
});

wxRoomsContainer.addEventListener('click', async (event) => {
    const button = event.target.closest('button[data-account]');
    if (!button || wxMutationPending) return;
    const { account, enabled } = button.dataset;
    if (enabled === undefined && !confirm(`确定要删除视频号「${account}」的监控吗？`)) return;

    button.disabled = true;
    try {
        if (enabled === undefined) {
            await updateWxRooms('/api/wx/rooms', 'DELETE', { account }, '已删除视频号监控');
        } else {
            const nextEnabled = enabled === 'true';
            await updateWxRooms('/api/wx/rooms/toggle', 'POST', { account, enabled: nextEnabled },
                nextEnabled ? '已恢复视频号监控' : '已暂停视频号监控');
        }
    } finally {
        button.disabled = false;
    }
});

const addRoomModal = document.getElementById('add-room-modal');
const topbarAddRoomBtn = document.getElementById('topbar-add-room-btn');
const cancelAddRoomBtn = document.getElementById('cancel-add-room-btn');
if (topbarAddRoomBtn && addRoomModal) {
    topbarAddRoomBtn.addEventListener('click', () => {
        updateAddRoomPathPreview();
        addRoomModal.classList.add('show');
        const urlInput = document.getElementById('room-url');
        if (urlInput) setTimeout(() => urlInput.focus(), 40);
    });
}
['room-url', 'room-anchor', 'room-ip'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.addEventListener('input', updateAddRoomPathPreview);
});
['edit-anchor', 'edit-ip'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.addEventListener('input', updateEditRoomPathPreview);
});
if (cancelAddRoomBtn && addRoomModal) {
    cancelAddRoomBtn.addEventListener('click', () => addRoomModal.classList.remove('show'));
}
if (addRoomModal) {
    addRoomModal.addEventListener('click', (e) => {
        if (e.target === addRoomModal) addRoomModal.classList.remove('show');
    });
}
const kpiCredCard = document.getElementById('kpi-cred-card');
if (kpiCredCard) {
    kpiCredCard.addEventListener('click', () => switchTab('credentials'));
}

document.getElementById('room-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const payload = {
        url: document.getElementById('room-url').value.trim(),
        anchor: document.getElementById('room-anchor').value.trim(),
        ip: (document.getElementById('room-ip')?.value || '').trim(),
        quality: document.getElementById('room-quality').value
    };
    try {
        await fetchJSON('/api/rooms', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        if (addRoomModal) addRoomModal.classList.remove('show');
        if (currentTab !== 'monitor') switchTab('monitor');
        setAlert('新增监控成功 🎉');
        document.getElementById('room-form').reset();
        updateAddRoomPathPreview();
        await refreshAll();
    } catch (error) {
        setAlert(error.message, 'error');
    }
});

document.getElementById('edit-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const url = document.getElementById('edit-url').value;
    const anchor = document.getElementById('edit-anchor').value.trim();
    const ip = (document.getElementById('edit-ip')?.value || '').trim();
    const quality = document.getElementById('edit-quality').value;

    try {
        await fetchJSON('/api/rooms/update', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url, anchor, ip, quality })
        });
        setAlert('更新成功 ✅', 'success', editAlert);
        setTimeout(() => {
            editModal.classList.remove('show');
            refreshAll();
        }, 1000);
    } catch (error) {
        setAlert(`更新失败: ${error.message}`, 'error', editAlert);
    }
});

document.getElementById('cancel-edit-btn').addEventListener('click', () => {
    editModal.classList.remove('show');
});

editModal.addEventListener('click', (e) => {
    if (e.target === editModal) {
        editModal.classList.remove('show');
    }
});

document.getElementById('close-player-btn').addEventListener('click', closeVideoPlayer);

playerModal.addEventListener('click', (e) => {
    if (e.target === playerModal) {
        closeVideoPlayer();
    }
});

// 侧边栏导航切换
document.querySelectorAll('.nav-item').forEach(item => {
    item.addEventListener('click', () => {
        switchTab(item.dataset.tab);
    });
});

loginForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    const username = document.getElementById('login-username').value.trim();
    const password = document.getElementById('login-password').value;
    const submitBtn = loginForm.querySelector('button[type="submit"]');
    submitBtn.disabled = true;
    try {
        const data = await fetchJSON('/api/auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username, password })
        });
        setAuthToken(data.token || '');
        authRequired = false;
        loginModal.classList.remove('show');
        document.getElementById('login-password').value = '';
        await refreshAll();
    } catch (error) {
        setAlert(error.message || '登录失败', 'error', loginAlert);
    } finally {
        submitBtn.disabled = false;
    }
});

logoutButton.addEventListener('click', async () => {
    try {
        await fetchJSON('/api/auth/logout', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: '{}'
        });
    } catch {
        // 忽略网络错误，始终清理本地令牌。
    }
    setAuthToken('');
    closeVideoPlayer();
    showLoginModal('已退出登录');
});

document.getElementById('refresh-button').addEventListener('click', () => {
    if (currentTab === 'logs') loadLogs();
    else if (currentTab === 'recordings') loadRecordings();
    else refreshAll();
});
document.getElementById('toggle-select-btn').addEventListener('click', toggleBatchMode);
document.getElementById('select-all-btn').addEventListener('click', selectAll);
document.getElementById('batch-pause-btn').addEventListener('click', () => batchToggle('pause'));
document.getElementById('batch-resume-btn').addEventListener('click', () => batchToggle('resume'));
document.getElementById('batch-delete-btn').addEventListener('click', batchDelete);

document.getElementById('room-search').addEventListener('input', () => renderRooms(cachedRooms));
document.getElementById('room-platform-filter').addEventListener('change', () => renderRooms(cachedRooms));
document.getElementById('room-status-filter').addEventListener('change', () => renderRooms(cachedRooms));
document.getElementById('room-group-mode').addEventListener('change', () => renderRooms(cachedRooms));

document.getElementById('open-import-btn').addEventListener('click', () => {
    importAlert.innerHTML = '';
    document.getElementById('import-text').value = '';
    const importIpEl = document.getElementById('import-ip');
    if (importIpEl) importIpEl.value = '';
    importModal.classList.add('show');
});
document.getElementById('cancel-import-btn').addEventListener('click', () => importModal.classList.remove('show'));
importModal.addEventListener('click', (e) => { if (e.target === importModal) importModal.classList.remove('show'); });
document.getElementById('import-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const text = document.getElementById('import-text').value;
    const quality = document.getElementById('import-quality').value;
    const ip = (document.getElementById('import-ip')?.value || '').trim();
    const btn = document.getElementById('submit-import-btn');
    btn.disabled = true;
    btn.textContent = '导入中...';
    try {
        const data = await fetchJSON('/api/rooms/batch/import', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ text, quality, ip })
        });
        const r = data.result;
        const summary = `成功导入 ${r.added_count} 个，跳过重复 ${r.skipped_count} 个${r.error_count ? `，格式无效 ${r.error_count} 个` : ''}`;
        setAlert(summary, r.added_count > 0 ? 'success' : 'error', importAlert);
        if (r.added_count > 0) {
            setAlert(summary + ' 🎉');
            await refreshAll();
            if (!r.error_count) {
                setTimeout(() => importModal.classList.remove('show'), 900);
            }
        }
    } catch (error) {
        setAlert(`导入失败: ${error.message}`, 'error', importAlert);
    } finally {
        btn.disabled = false;
        btn.textContent = '开始导入';
    }
});

document.getElementById('open-cred-btn').addEventListener('click', () => openCookieModal());
document.getElementById('open-qr-cred-btn').addEventListener('click', () => openQrCookieModal());
qrPlatformSelect.addEventListener('change', () => startQrSessionForPlatform(qrPlatformSelect.value));
qrRefreshBtn.addEventListener('click', () => startQrSessionForPlatform(qrPlatformSelect.value));
qrCloseBtn.addEventListener('click', () => closeQrCookieModal());
qrCookieModal.addEventListener('click', (e) => { if (e.target === qrCookieModal) closeQrCookieModal(); });
document.getElementById('cancel-cred-btn').addEventListener('click', () => cookieModal.classList.remove('show'));
document.getElementById('clear-cred-btn').addEventListener('click', () => clearPlatformCookie(cookiePlatformSelect.value));
cookieModal.addEventListener('click', (e) => { if (e.target === cookieModal) cookieModal.classList.remove('show'); });
document.getElementById('cred-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const platform = cookiePlatformSelect.value;
    const cookie = document.getElementById('cred-value').value.trim();
    const btn = document.getElementById('submit-cred-btn');
    btn.disabled = true;
    btn.textContent = '保存中...';
    try {
        await fetchJSON('/api/cookies/update', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ platform, cookie })
        });
        cookieModal.classList.remove('show');
        setAlert(
            cookie ? `已更新「${platform}」Cookie 并触发健康复检 ✅` : `已清除「${platform}」Cookie ✅`,
            'success',
            cookieSectionAlert
        );
        await refreshAll();
    } catch (error) {
        setAlert(`保存失败: ${error.message}`, 'error', cookieModalAlert);
    } finally {
        btn.disabled = false;
        btn.textContent = '保存并生效';
    }
});

document.getElementById('rec-search').addEventListener('input', () => {
    recordingsPage = 1;
    renderRecordings(cachedRecordings, cachedArchiveStatus);
});
document.getElementById('rec-ext-filter').addEventListener('change', () => {
    recordingsPage = 1;
    renderRecordings(cachedRecordings, cachedArchiveStatus);
});
document.getElementById('rec-page-size').addEventListener('change', () => {
    recordingsPage = 1;
    renderRecordings(cachedRecordings, cachedArchiveStatus);
});

basicSettingsForm.addEventListener('input', () => { basicSettingsDirty = true; });
basicSettingsForm.addEventListener('change', () => { basicSettingsDirty = true; });
basicSettingsForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    const btn = document.getElementById('bs-save-btn');
    btn.disabled = true;
    btn.textContent = '保存中...';
    try {
        const scKeyVal = (document.getElementById('bs-serverchan-key')?.value || '').trim();
        let channelsVal = document.getElementById('bs-push-channels').value.trim();
        if (scKeyVal && !channelsVal) {
            channelsVal = 'server酱';
            document.getElementById('bs-push-channels').value = channelsVal;
        }
        const payload = {
            delay_seconds: Number(document.getElementById('bs-delay').value),
            peak_delay_seconds: Number(document.getElementById('bs-peak-delay')?.value || document.getElementById('bs-delay').value),
            peak_hours: (document.getElementById('bs-peak-hours')?.value || '').trim(),
            quiet_hours: (document.getElementById('bs-quiet-hours')?.value || '').trim(),
            default_quality: document.getElementById('bs-quality').value,
            video_format: document.getElementById('bs-format').value,
            folder_layout: document.getElementById('bs-folder-layout')?.value || 'ip_first',
            folder_by_time: Boolean(document.getElementById('bs-folder-by-time')?.checked),
            split_seconds: Number(document.getElementById('bs-split-seconds').value),
            disk_limit_gb: Number(document.getElementById('bs-disk-limit').value),
            max_threads: Number(document.getElementById('bs-max-threads').value),
            push_channels: channelsVal,
            split_enabled: document.getElementById('bs-split-enabled').checked,
            convert_to_mp4: document.getElementById('bs-convert-mp4').checked,
            push_on_start: document.getElementById('bs-push-start').checked,
            push_on_end: document.getElementById('bs-push-end').checked,
            notify_only: document.getElementById('bs-notify-only').checked
        };
        if (scKeyVal) {
            payload.server_chan_key = scKeyVal;
        }
        const data = await fetchJSON('/api/settings/basic', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        basicSettingsDirty = false;
        renderBasicSettings(data.settings);
        renderRooms(cachedRooms);
        setAlert('常用设置已保存，将在 3 秒内自动热生效 ✅', 'success', basicSettingsAlert);
    } catch (error) {
        setAlert(`保存失败: ${error.message}`, 'error', basicSettingsAlert);
    } finally {
        btn.disabled = false;
        btn.textContent = '保存设置（热生效）';
    }
});

testPushBtn.addEventListener('click', async () => {
    testPushBtn.disabled = true;
    const origText = testPushBtn.textContent;
    testPushBtn.textContent = '发送测试中...';
    try {
        const data = await fetchJSON('/api/push/test', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: '{}'
        });
        const r = data.result;
        const summary = (r.channels || [])
            .map(c => `${c.channel}:${c.ok ? '成功' : '失败(' + (c.detail || '请检查配置') + ')'}`)
            .join('；');
        setAlert(
            `测试推送完成（成功 ${r.success_count} / 失败 ${r.error_count}）：${summary}`,
            r.error_count === 0 ? 'success' : 'error',
            basicSettingsAlert
        );
    } catch (error) {
        setAlert(`测试推送失败: ${error.message}`, 'error', basicSettingsAlert);
    } finally {
        testPushBtn.disabled = false;
        testPushBtn.textContent = origText;
    }
});

document.getElementById('refresh-logs-btn').addEventListener('click', loadLogs);

retentionForm.addEventListener('input', () => { retentionDirty = true; });
retentionForm.addEventListener('change', () => { retentionDirty = true; });
retentionForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    const btn = document.getElementById('ret-save-btn');
    btn.disabled = true;
    btn.textContent = '保存中...';
    try {
        const data = await fetchJSON('/api/retention', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(readRetentionDraftPayload())
        });
        retentionDirty = false;
        renderRetentionPolicy(data.policy);
        setAlert('自动清理策略已保存 ✅', 'success', retentionAlert);
    } catch (error) {
        setAlert(`保存失败: ${error.message}`, 'error', retentionAlert);
    } finally {
        btn.disabled = false;
        btn.textContent = '保存策略';
    }
});

document.getElementById('ret-preview-btn').addEventListener('click', async () => {
    const btn = document.getElementById('ret-preview-btn');
    btn.disabled = true;
    btn.textContent = '预览计算中...';
    try {
        const data = await fetchJSON('/api/retention/preview', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(readRetentionDraftPayload())
        });
        const plan = data.plan;
        retentionPreviewBox.style.display = 'block';
        if (!plan.candidate_count) {
            retentionPreviewBox.innerHTML = `<div class="muted">按当前规则（共 ${escapeHTML(plan.total_files)} 个文件 / ${escapeHTML(plan.total_gb)} GB），暂无需要清理的旧录播文件。</div>`;
        } else {
            const itemsHtml = plan.candidates.slice(0, 50).map(c =>
                `<div>• <strong>${escapeHTML(c.filename)}</strong> (${escapeHTML(c.size_mb)} MB · ${escapeHTML(c.modified)} · ${escapeHTML(c.reason)})</div>`
            ).join('');
            const more = plan.candidate_count > 50 ? `<div class="muted">... 还有 ${plan.candidate_count - 50} 个文件</div>` : '';
            retentionPreviewBox.innerHTML = `
                <div style="margin-bottom:8px;"><strong>试运行预览：</strong>将清理 <strong>${escapeHTML(plan.candidate_count)}</strong> 个文件，预计释放 <strong>${escapeHTML(plan.reclaim_gb)} GB (${escapeHTML(plan.reclaim_mb)} MB)</strong></div>
                ${itemsHtml}${more}
            `;
        }
    } catch (error) {
        setAlert(`预览失败: ${error.message}`, 'error', retentionAlert);
    } finally {
        btn.disabled = false;
        btn.textContent = '👁 预览将清理文件';
    }
});

document.getElementById('ret-run-btn').addEventListener('click', async () => {
    const draft = readRetentionDraftPayload();
    if (!draft.max_days && !draft.max_gb) {
        setAlert('请先设置「保留天数」或「录播目录上限 GB」后再执行清理', 'error', retentionAlert);
        return;
    }
    if (!confirm(`确定要按当前条件（保留天数=${draft.max_days}，上限=${draft.max_gb}GB）立即清理旧录播吗？\n\n建议先点「预览将清理文件」确认清单！`)) {
        return;
    }
    const btn = document.getElementById('ret-run-btn');
    btn.disabled = true;
    btn.textContent = '清理中...';
    try {
        const data = await fetchJSON('/api/retention/run', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(draft)
        });
        const r = data.result;
        setAlert(`清理完成：已删除 ${r.deleted_count} 个文件，释放 ${r.freed_gb} GB (${r.freed_mb} MB) ✅`, 'success', retentionAlert);
        retentionPreviewBox.style.display = 'none';
        await loadRecordings();
    } catch (error) {
        setAlert(`清理失败: ${error.message}`, 'error', retentionAlert);
    } finally {
        btn.disabled = false;
        btn.textContent = '🧹 立即执行清理';
    }
});
document.getElementById('log-file-select').addEventListener('change', loadLogs);
document.getElementById('log-level-select').addEventListener('change', loadLogs);
document.getElementById('log-lines-select').addEventListener('change', loadLogs);
document.getElementById('log-keyword').addEventListener('input', () => {
    clearTimeout(window._logSearchTimer);
    window._logSearchTimer = setTimeout(loadLogs, 250);
});

async function bootstrapDashboard() {
    try {
        const authStatus = await fetchJSON('/api/auth/status');
        if (authStatus.enabled) {
            logoutButton.style.display = 'inline-block';
            if (authStatus.username) {
                document.getElementById('login-username').value = authStatus.username;
            }
            if (!authStatus.authenticated) {
                showLoginModal();
                return;
            }
        }
    } catch {
        // 回落至直接刷新
    }
    await refreshAll();
}

bootstrapDashboard();
setInterval(() => {
    if (authRequired) return;
    if (['monitor', 'credentials', 'settings'].includes(currentTab)) {
        refreshAll();
    } else if (currentTab === 'recordings' && nasEnabled) {
        loadRecordings();
    }
}, 10000);
setInterval(() => {
    if (authRequired) return;
    if (currentTab === 'logs' && document.getElementById('log-autofollow')?.checked) {
        loadLogs();
    }
}, 5000);
