/**
 * Pinterest Archive Saver - Content Script
 * Intercepts Save button clicks and saves pins to local archive.
 * Also adds archive status icons to pins on profile/favorites pages.
 */

(function() {
    'use strict';

    let archivedPinIds = new Set();
    let pendingPins = new Map(); // pin_id -> file_id (best known), awaiting check
    let pinFileIds = new Map(); // pin_id -> best known file_id
    let checkedPins = new Map(); // pin_id -> file_id used in the last successful check
    let inFlightPins = new Set(); // pin ids currently being checked
    let savingPins = new Set(); // pin ids with a save in flight
    let iconPinIds = new Set(); // pin ids that already have an icon in the DOM
    let checkDebounceTimer = null;
    let retryTimer = null;
    let retryDelay = 1000;

    /**
     * Make API request via background script to bypass PNA restrictions.
     * The background script owns the server address, so only the path travels here.
     * @param {string} path - API path, must be one of the allowlisted routes
     * @param {Object} options - Fetch options
     * @returns {Promise<Object>} Response data
     */
    async function apiRequest(path, options = {}) {
        return new Promise((resolve, reject) => {
            // An extension reloaded while Pinterest was open leaves this page without its
            // bridge: `chrome.runtime` is undefined and sendMessage throws a TypeError, which
            // reads as a save that broke rather than as a page that needs a refresh
            const runtime = typeof chrome !== 'undefined' ? chrome.runtime : undefined;
            if (!runtime || !runtime.id) {
                const stale = new Error('extension was reloaded — refresh this page to save again');
                stale.code = 'STALE_PAGE';
                reject(stale);
                return;
            }

            try {
                runtime.sendMessage(
                    { type: 'API_REQUEST', path, options },
                    (response) => {
                        if (runtime.lastError) {
                            reject(new Error(runtime.lastError.message));
                        } else if (response && response.success) {
                            resolve(response.data);
                        } else {
                            const error = new Error((response && response.error) || 'no answer from the extension');
                            error.code = response && response.code;
                            reject(error);
                        }
                    }
                );
            } catch (error) {
                // Same cause, another shape: the port to the worker is gone
                error.code = 'STALE_PAGE';
                reject(error);
            }
        });
    }

    /**
     * Pick the notification text for a failed API request
     * @param {Error} error - Rejection from apiRequest, may carry a `code`
     * @param {string} fallback - Text for every other failure
     * @returns {string} Message to show the user
     */
    function apiErrorMessage(error, fallback) {
        if (error.code === 'STALE_PAGE') {
            return 'The extension was updated — reload this page and save again.';
        }
        if (error.code === 'NO_PERMISSION') {
            return 'Access to this server is not granted — grant it in the extension settings.';
        }
        if (error.code === 'NOT_AUTHENTICATED') {
            return 'Cloudflare Access needs a sign-in — open the archive in this browser first.';
        }
        return fallback;
    }

    /**
     * Extract pin ID from URL
     * @param {string} url - URL to extract pin ID from
     * @returns {string|null} Pin ID or null
     */
    function getPinIdFromUrl(url) {
        const match = url.match(/\/pin\/(\d+)/);
        return match ? match[1] : null;
    }

    /**
     * Build original URL from file ID
     * @param {string} fileId - 32-character file hash
     * @param {string} extension - File extension (jpg when the format is unknown)
     * @returns {string} Original image URL
     */
    function buildOriginalUrl(fileId, extension) {
        // HEIC is requested as it is: the server converts it to JPEG (src/images.py),
        // and a made-up .jpg URL would only fall back to a smaller sized copy.
        const safeExt = ['jpg', 'jpeg', 'png', 'gif', 'webp', 'avif', 'heic', 'heif']
            .includes(extension.toLowerCase()) ? extension : 'jpg';
        return `https://i.pinimg.com/originals/${fileId.slice(0,2)}/${fileId.slice(2,4)}/${fileId.slice(4,6)}/${fileId}.${safeExt}`;
    }

    /**
     * Extract file ID from image URL or src
     * @param {string} src - Image source URL
     * @returns {{fileId: string, extension: string}|null} File info or null
     */
    function extractFileId(src) {
        const match = src.match(/([a-f0-9]{32})\.(\w+)(?:\?|$)/i);
        if (match) {
            return { fileId: match[1], extension: match[2] };
        }
        return null;
    }

    /**
     * Extract original image URL from the page
     */
    function getOriginalImageUrl() {
        // Priority 1: Find main pin image by elementtiming attribute (Story Pins)
        const mainPinImage = document.querySelector('img[elementtiming="StoryPinImageBlock-MainPinImage"]');
        if (mainPinImage) {
            const src = mainPinImage.src;
            const fileInfo = extractFileId(src);
            if (fileInfo) {
                return buildOriginalUrl(fileInfo.fileId, fileInfo.extension);
            }
        }

        // Priority 2: Find closeup image by data-test-id
        const closeupImage = document.querySelector('[data-test-id="closeup-image"] img, [data-test-id="pin-closeup-image"] img');
        if (closeupImage) {
            const src = closeupImage.src;
            const fileInfo = extractFileId(src);
            if (fileInfo) {
                return buildOriginalUrl(fileInfo.fileId, fileInfo.extension);
            }
        }

        // Priority 3: Find image in srcset with /originals/ (but exclude related pins)
        const mainContainer = document.querySelector('[data-test-id="closeup-container"], [data-test-id="story-pin-image-block"]');
        if (mainContainer) {
            const images = mainContainer.querySelectorAll('img[srcset]');
            for (const img of images) {
                const srcset = img.getAttribute('srcset') || '';
                const match = srcset.match(/(https:\/\/i\.pinimg\.com\/originals\/[^\s,]+)/);
                if (match) {
                    return match[1];
                }
            }
        }

        // Priority 4: Find any image with /originals/ in main container
        if (mainContainer) {
            const images = mainContainer.querySelectorAll('img[src*="pinimg.com"]');
            for (const img of images) {
                const src = img.src;
                if (src.includes('/originals/')) {
                    return src.split('?')[0];
                }
                // Try to construct original URL from any resolution
                const fileInfo = extractFileId(src);
                if (fileInfo) {
                    return buildOriginalUrl(fileInfo.fileId, fileInfo.extension);
                }
            }
        }

        // Fallback: Search all images with srcset containing /originals/
        const allSrcsetImages = document.querySelectorAll('img[srcset]');
        for (const img of allSrcsetImages) {
            const srcset = img.getAttribute('srcset') || '';
            const match = srcset.match(/(https:\/\/i\.pinimg\.com\/originals\/[^\s,]+)/);
            if (match) {
                return match[1];
            }
        }

        // Last resort: Try to construct from any pinimg image
        const allImages = document.querySelectorAll('img[src*="pinimg.com"]');
        for (const img of allImages) {
            const src = img.src;
            if (src.includes('/originals/')) {
                return src.split('?')[0];
            }
        }

        for (const img of allImages) {
            const fileInfo = extractFileId(img.src);
            if (fileInfo) {
                return buildOriginalUrl(fileInfo.fileId, fileInfo.extension);
            }
        }

        return null;
    }

    /**
     * Show notification popup
     */
    function showNotification(message, type = 'success') {
        // Remove existing notification
        const existing = document.getElementById('pinterest-archive-notification');
        if (existing) {
            existing.remove();
        }

        const notification = document.createElement('div');
        notification.id = 'pinterest-archive-notification';
        notification.className = `pa-notification pa-notification-${type}`;
        notification.innerHTML = `
            <div class="pa-notification-icon">${type === 'success' ? '✓' : type === 'error' ? '✗' : type === 'exists' ? 'ℹ' : '⏳'}</div>
            <div class="pa-notification-message">${message}</div>
        `;

        document.body.appendChild(notification);

        // Animate in
        requestAnimationFrame(() => {
            notification.classList.add('pa-notification-show');
        });

        // Auto-hide after 3 seconds
        setTimeout(() => {
            notification.classList.remove('pa-notification-show');
            setTimeout(() => notification.remove(), 300);
        }, 3000);
    }

    /**
     * Save pin to archive
     */
    async function saveToArchive(pinId, originalUrl) {
        showNotification('Saving to archive...', 'loading');

        try {
            const result = await apiRequest('/api/pins', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify({
                    pin_id: pinId,
                    original_url: originalUrl
                })
            });

            if (result.status === 'exists') {
                showNotification('Pin already in archive', 'exists');
            } else {
                showNotification('Pin saved to archive!', 'success');
            }

        } catch (error) {
            console.error('Pinterest Archive Saver error:', error);
            showNotification(apiErrorMessage(error, `Error: ${error.message}`), 'error');
        }
    }

    /**
     * Handle Save button click
     */
    function handleSaveClick(event) {
        const pinId = getPinIdFromUrl(window.location.href);
        if (!pinId) {
            console.log('Pinterest Archive: No pin ID found in URL');
            return;
        }

        const originalUrl = getOriginalImageUrl();
        if (!originalUrl) {
            showNotification('Could not find original image', 'error');
            return;
        }

        // One click can match several selectors above (a wrapper and the button inside
        // it), and each match has its own listener: send the pin once.
        if (savingPins.has(pinId)) return;
        savingPins.add(pinId);

        // Save to archive (don't prevent default - let Pinterest save work too)
        saveToArchive(pinId, originalUrl).finally(() => savingPins.delete(pinId));
    }

    /**
     * Find and attach to Save buttons
     */
    function attachToSaveButtons() {
        // Pinterest uses various selectors for Save button
        const saveButtonSelectors = [
            '[data-test-id="PinBetterSaveButton"]',
            '[data-test-id="save-button"]',
            'button[aria-label*="Save"]',
            'button[aria-label*="Сохранить"]',
            'div[data-test-id="save-button"]'
        ];

        for (const selector of saveButtonSelectors) {
            const buttons = document.querySelectorAll(selector);
            buttons.forEach(button => {
                if (!button.dataset.archiveAttached) {
                    button.dataset.archiveAttached = 'true';
                    button.addEventListener('click', handleSaveClick, true);
                }
            });
        }
    }

    /**
     * Initialize observer for dynamic content
     */
    function initObserver() {
        const observer = new MutationObserver((mutations) => {
            let shouldCheck = false;
            for (const mutation of mutations) {
                if (mutation.addedNodes.length > 0) {
                    shouldCheck = true;
                    break;
                }
            }
            if (shouldCheck) {
                attachToSaveButtons();
            }
        });

        observer.observe(document.body, {
            childList: true,
            subtree: true
        });
    }

    // ==========================================
    // FAVORITES/PROFILE PAGE FUNCTIONALITY
    // ==========================================

    /**
     * Check if current page is a profile/favorites page (grid of pins)
     * @returns {boolean} True if on profile page
     */
    function isProfilePage() {
        const url = window.location.href;
        // Profile pages: pinterest.com/username/ or pinterest.com/username/_saved/
        return url.match(/pinterest\.com\/[^\/]+\/?(_saved|_created)?/i) && !url.includes('/pin/');
    }

    /**
     * Find all pin elements on the page
     * @returns {NodeListOf<Element>} Pin elements
     */
    function findPinElements() {
        // Pinterest uses data-test-id="pin" or links containing /pin/
        return document.querySelectorAll('[data-test-id="pin"], [data-test-id="pinWrapper"], a[href*="/pin/"]');
    }

    /**
     * Extract pin ID from a pin element
     * @param {Element} element - Pin element
     * @returns {string|null} Pin ID or null
     */
    function getPinIdFromElement(element) {
        // Try to find link with pin ID
        const link = element.tagName === 'A' ? element : element.querySelector('a[href*="/pin/"]');
        if (link) {
            const pinId = getPinIdFromUrl(link.href);
            if (pinId) return pinId;
        }
        return null;
    }

    /**
     * Extract file ID from a pin element on grid
     * @param {Element} element - Pin element
     * @returns {string|null} File ID (32-char hash) or null
     */
    function getFileIdFromPinElement(element) {
        const img = element.querySelector('img[src*="pinimg.com"]');
        if (img) {
            const fileInfo = extractFileId(img.src);
            if (fileInfo) {
                return fileInfo.fileId;
            }
        }
        return null;
    }

    /**
     * Extract original image URL from a pin element on grid
     * @param {Element} element - Pin element
     * @returns {string|null} Original image URL or null
     */
    function getOriginalUrlFromPinElement(element) {
        const img = element.querySelector('img[src*="pinimg.com"]');
        if (img) {
            const fileInfo = extractFileId(img.src);
            if (fileInfo) {
                return buildOriginalUrl(fileInfo.fileId, fileInfo.extension);
            }
        }
        return null;
    }

    /**
     * Check which pins are archived (batch request)
     * @param {Map} pinsMap - Map of pin_id -> file_id
     */
    async function checkArchivedPins(pinsMap) {
        if (pinsMap.size === 0) return;
        
        const pins = Array.from(pinsMap.entries()).map(([pin_id, file_id]) => ({ pin_id, file_id: file_id || null }));
        
        try {
            const data = await apiRequest('/api/pins/check', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ pins })
            });
            
            const existing = Array.isArray(data && data.existing) ? data.existing : [];
            existing.forEach(id => archivedPinIds.add(id));
            
            // Remember what was checked and with which file_id, so a pin is only
            // re-checked when a better file_id becomes known for it.
            pinsMap.forEach((fileId, pinId) => checkedPins.set(pinId, fileId || null));
            
            retryDelay = 1000;
            updateArchiveIcons();
        } catch (error) {
            console.error('Pinterest Archive: Failed to check pins, will retry', error);
            
            // Re-queue the failed pins instead of leaving them marked as
            // "not archived" forever, keeping the best known file_id.
            pinsMap.forEach((fileId, pinId) => {
                if (!archivedPinIds.has(pinId)) {
                    pendingPins.set(pinId, pinFileIds.get(pinId) || fileId || null);
                }
            });
            scheduleRetry();
        } finally {
            pinsMap.forEach((_fileId, pinId) => inFlightPins.delete(pinId));
        }
    }

    /**
     * Queue a pin for an existence check unless it is already resolved
     * @param {string} pinId - Pin ID
     */
    function queuePinForCheck(pinId) {
        if (archivedPinIds.has(pinId) || inFlightPins.has(pinId)) return;
        
        const knownFileId = pinFileIds.get(pinId) || null;
        
        // Already checked and there is nothing new to look up
        if (checkedPins.has(pinId) && checkedPins.get(pinId) === knownFileId) return;
        
        pendingPins.set(pinId, knownFileId);
        scheduleArchiveCheck();
    }

    /**
     * Schedule a debounced check for new pins
     */
    function scheduleArchiveCheck() {
        if (checkDebounceTimer) {
            clearTimeout(checkDebounceTimer);
        }
        checkDebounceTimer = setTimeout(() => {
            checkDebounceTimer = null;
            flushPendingChecks();
        }, 500);
    }

    /**
     * Retry a failed check with exponential backoff
     */
    function scheduleRetry() {
        if (retryTimer) return;
        retryTimer = setTimeout(() => {
            retryTimer = null;
            flushPendingChecks();
            retryDelay = Math.min(retryDelay * 2, 15000);
        }, retryDelay);
    }

    /**
     * Send all queued pins to the server in one batch
     */
    function flushPendingChecks() {
        if (pendingPins.size === 0) return;
        
        const pinsToCheck = new Map(pendingPins);
        pendingPins.clear();
        pinsToCheck.forEach((_fileId, pinId) => inFlightPins.add(pinId));
        checkArchivedPins(pinsToCheck);
    }

    /**
     * Create archive icon element
     * @param {string} pinId - Pin ID
     * @param {boolean} isArchived - Whether pin is archived
     * @returns {HTMLElement} Icon element
     */
    function createArchiveIcon(pinId, isArchived) {
        const icon = document.createElement('div');
        icon.className = `pa-archive-icon ${isArchived ? 'pa-archived' : 'pa-not-archived'}`;
        icon.dataset.pinId = pinId;
        icon.title = isArchived ? 'In archive' : 'Click to save to archive';
        icon.innerHTML = isArchived ? '✓' : '↓';
        
        if (!isArchived) {
            icon.addEventListener('click', handleArchiveIconClick);
        }
        
        return icon;
    }

    /**
     * Handle click on archive icon
     * @param {Event} event - Click event
     */
    async function handleArchiveIconClick(event) {
        event.preventDefault();
        event.stopPropagation();
        
        const icon = event.currentTarget;
        const pinId = icon.dataset.pinId;
        
        if (!pinId || archivedPinIds.has(pinId)) return;
        
        // Find the pin element and extract image URL
        const pinElement = icon.closest('[data-test-id="pin"], [data-test-id="pinWrapper"]') || 
                          icon.closest('div').parentElement;
        const originalUrl = getOriginalUrlFromPinElement(pinElement);
        
        if (!originalUrl) {
            showNotification('Could not find image URL', 'error');
            return;
        }
        
        // Update icon to loading state
        icon.innerHTML = '⏳';
        icon.classList.remove('pa-not-archived');
        icon.classList.add('pa-loading');
        
        // Save to archive
        try {
            const result = await apiRequest('/api/pins', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    pin_id: pinId,
                    original_url: originalUrl
                })
            });
            
            archivedPinIds.add(pinId);
            const fileInfo = extractFileId(originalUrl);
            if (fileInfo) {
                pinFileIds.set(pinId, fileInfo.fileId);
            }
            
            // Update icon to archived state
            icon.innerHTML = '✓';
            icon.classList.remove('pa-loading');
            icon.classList.add('pa-archived');
            icon.title = 'In archive';
            icon.removeEventListener('click', handleArchiveIconClick);
            updateArchiveIcons();
            
            if (result.status === 'exists') {
                showNotification(`Pin ${pinId} already in archive`, 'exists');
            } else {
                showNotification(`Pin ${pinId} saved!`, 'success');
            }
        } catch (error) {
            // Revert icon state
            icon.innerHTML = '↓';
            icon.classList.remove('pa-loading');
            icon.classList.add('pa-not-archived');
            showNotification(apiErrorMessage(error, `Failed to save pin ${pinId}`), 'error');
        }
    }

    /**
     * Check whether an icon for the given pin already exists in the DOM
     * @param {string} pinId - Pin ID
     * @param {Element|null} card - Pin card element to search in first
     * @returns {boolean} True if the icon already exists
     */
    function hasArchiveIcon(pinId, card) {
        if (card && card.querySelector(`.pa-archive-icon[data-pin-id="${pinId}"]`)) {
            return true;
        }
        if (iconPinIds.has(pinId)) {
            const existing = document.querySelector(`.pa-archive-icon[data-pin-id="${pinId}"]`);
            if (existing) {
                return true;
            }
            iconPinIds.delete(pinId);
        }
        return false;
    }

    /**
     * Add archive icons to pin elements
     */
    function addArchiveIcons() {
        const pinElements = findPinElements();
        
        pinElements.forEach(element => {
            const pinId = getPinIdFromElement(element);
            if (!pinId) return;
            
            // Remember the best known file_id for this pin (never overwrite with null)
            const fileId = getFileIdFromPinElement(element);
            if (fileId) {
                pinFileIds.set(pinId, fileId);
            }
            
            // Already processed: just make sure the pin is queued for a check
            if (element.dataset.paProcessed) {
                queuePinForCheck(pinId);
                return;
            }
            
            element.dataset.paProcessed = 'true';
            
            // A pin card contains several links to the same pin, so skip
            // elements that already have an icon to avoid duplicate icons.
            const card = element.closest('[data-test-id="pin"], [data-test-id="pinWrapper"]');
            if (hasArchiveIcon(pinId, card)) {
                queuePinForCheck(pinId);
                return;
            }
            
            // Find the container to add icon to
            let container = element;
            if (element.tagName === 'A') {
                container = element.parentElement;
            }
            
            // Make container relative for absolute positioning
            if (getComputedStyle(container).position === 'static') {
                container.style.position = 'relative';
            }
            
            // Create and add icon
            const isArchived = archivedPinIds.has(pinId);
            const icon = createArchiveIcon(pinId, isArchived);
            container.appendChild(icon);
            iconPinIds.add(pinId);
            
            // Queue a check if the pin state is not known yet
            queuePinForCheck(pinId);
        });
    }

    /**
     * Update archive icons based on current archivedPinIds set
     */
    function updateArchiveIcons() {
        document.querySelectorAll('.pa-archive-icon').forEach(icon => {
            const pinId = icon.dataset.pinId;
            if (archivedPinIds.has(pinId) && !icon.classList.contains('pa-archived')) {
                icon.innerHTML = '✓';
                icon.classList.remove('pa-not-archived', 'pa-loading');
                icon.classList.add('pa-archived');
                icon.title = 'In archive';
                icon.removeEventListener('click', handleArchiveIconClick);
            }
        });
    }

    // ==========================================
    // INITIALIZATION
    // ==========================================

    /**
     * Initialize observer for dynamic content
     */
    function initObserver() {
        const observer = new MutationObserver((mutations) => {
            let shouldCheck = false;
            for (const mutation of mutations) {
                if (mutation.addedNodes.length > 0) {
                    shouldCheck = true;
                    break;
                }
            }
            if (shouldCheck) {
                attachToSaveButtons();
                if (isProfilePage()) {
                    addArchiveIcons();
                }
            }
        });

        observer.observe(document.body, {
            childList: true,
            subtree: true
        });
    }

    /**
     * Create and add sync button to page
     */
    function addSyncButton() {
        if (document.querySelector('.pa-sync-button')) return;

        const button = document.createElement('button');
        button.className = 'pa-sync-button';
        button.innerHTML = '<span class="pa-sync-icon">🔄</span> Sync to Pinterest';
        button.title = 'Add archived pins to Pinterest favorites';

        button.addEventListener('click', handleSyncClick);
        document.body.appendChild(button);
    }

    /**
     * Show sync status message
     * @param {string} message - Status message
     * @param {string} type - 'info', 'success', or 'error'
     */
    function showSyncStatus(message, type = 'info') {
        let statusEl = document.querySelector('.pa-sync-status');
        
        if (!statusEl) {
            statusEl = document.createElement('div');
            statusEl.className = 'pa-sync-status';
            document.body.appendChild(statusEl);
        }

        statusEl.textContent = message;
        statusEl.className = 'pa-sync-status';
        
        if (type === 'success') {
            statusEl.classList.add('pa-sync-success');
        } else if (type === 'error') {
            statusEl.classList.add('pa-sync-error');
        }

        // Auto-hide after 5 seconds for success/error
        if (type !== 'info') {
            setTimeout(() => {
                statusEl.remove();
            }, 5000);
        }
    }

    /**
     * Handle sync button click
     */
    async function handleSyncClick() {
        const button = document.querySelector('.pa-sync-button');
        if (!button || button.disabled) return;

        button.disabled = true;
        button.innerHTML = '<span class="pa-sync-icon">⏳</span> Syncing...';
        showSyncStatus('Fetching pins from archive...');

        try {
            // Get all non-deleted pins from archive server via background script
            const data = await apiRequest('/api/pins/sync', {
                method: 'GET'
            });

            const pinIds = data.pin_ids;

            if (pinIds.length === 0) {
                showSyncStatus('No pins to sync', 'success');
                button.disabled = false;
                button.innerHTML = '<span class="pa-sync-icon">🔄</span> Sync to Pinterest';
                return;
            }

            showSyncStatus(`Syncing ${pinIds.length} pins...`);

            const result = await syncPinsToPinterest(pinIds);

            showSyncStatus(`Done: ${result.added} added, ${result.failed} failed`, 'success');

        } catch (error) {
            showSyncStatus(apiErrorMessage(error, `Error: ${error.message}`), 'error');
        }

        button.disabled = false;
        button.innerHTML = '<span class="pa-sync-icon">🔄</span> Sync to Pinterest';
    }

    /**
     * Initialize the extension
     */
    function init() {
        attachToSaveButtons();
        initObserver();
        
        // If on profile page, add archive icons
        if (isProfilePage()) {
            addArchiveIcons();
        }

        // Add sync button to all Pinterest pages
        addSyncButton();
        
        console.log('Pinterest Archive Saver initialized');
    }

    // Wait for DOM ready
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }

    /**
     * Generate UUID v4
     * @returns {string} UUID string
     */
    function generateUUID() {
        return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function(c) {
            const r = Math.random() * 16 | 0;
            const v = c === 'x' ? r : (r & 0x3 | 0x8);
            return v.toString(16);
        });
    }

    /**
     * Get CSRF token from cookies
     * @returns {string} CSRF token or empty string
     */
    function getCSRFToken() {
        const match = document.cookie.match(/csrftoken=([^;]+)/);
        return match ? match[1] : '';
    }

    /**
     * Generate random hex string for tracing
     * @param {number} length - Length of hex string
     * @returns {string} Random hex string
     */
    function generateTraceId(length = 16) {
        let result = '';
        const chars = '0123456789abcdef';
        for (let i = 0; i < length; i++) {
            result += chars[Math.floor(Math.random() * chars.length)];
        }
        return result;
    }

    /**
     * Add pin to Pinterest favorites via RepinResource API
     * @param {string} pinId - Pin ID to add
     * @returns {Promise<boolean>} True if successful
     */
    async function addPinToFavorites(pinId) {
        const data = {
            options: {
                carousel_slot_index: 0,
                description: " ",
                is_buyable_pin: false,
                is_promoted: false,
                is_removable: false,
                link: null,
                pin_id: pinId,
                title: "",
                aux_data: {
                    board_picker_suggested_boards: "[]"
                }
            },
            context: {}
        };

        const body = `source_url=${encodeURIComponent(`/pin/${pinId}/`)}&data=${encodeURIComponent(JSON.stringify(data))}`;
        const csrfToken = getCSRFToken();
        const traceId = generateTraceId();
        
        // Use same domain as current page to avoid CORS issues
        const currentDomain = window.location.origin;

        try {
            const response = await fetch(`${currentDomain}/resource/RepinResource/create/`, {
                method: 'POST',
                headers: {
                    'Accept': 'application/json, text/javascript, */*, q=0.01',
                    'Accept-Language': 'ru',
                    'Content-Type': 'application/x-www-form-urlencoded',
                    'Cache-Control': 'no-cache',
                    'Pragma': 'no-cache',
                    'X-Requested-With': 'XMLHttpRequest',
                    'X-CSRFToken': csrfToken,
                    'X-App-Version': '572b848',
                    'X-Pinterest-AppState': 'active',
                    'X-Pinterest-Source-Url': `/pin/${pinId}/`,
                    'X-Pinterest-PWS-Handler': 'www/pin/[id].js',
                    'X-B3-TraceId': traceId,
                    'X-B3-SpanId': generateTraceId(),
                    'X-B3-ParentSpanId': traceId,
                    'X-B3-Flags': '0'
                },
                body: body,
                credentials: 'include',
                mode: 'same-origin',
                referrer: `${currentDomain}/`,
                referrerPolicy: 'strict-origin-when-cross-origin'
            });

            if (!response.ok) {
                return false;
            }

            const result = await response.json();
            return result?.resource_response?.status === 'success';
        } catch (error) {
            console.error(`Pinterest Archive: Failed to add pin ${pinId}:`, error);
            return false;
        }
    }

    /**
     * Sync pins to Pinterest favorites
     * @param {string[]} pinIds - Array of pin IDs to sync
     * @returns {Promise<{success: boolean, added: number, failed: number, total: number}>}
     */
    async function syncPinsToPinterest(pinIds) {
        let added = 0;
        let failed = 0;

        for (const pinId of pinIds) {
            const success = await addPinToFavorites(pinId);
            if (success) {
                added++;
                console.log(`Pinterest Archive: Pin ${pinId} added to favorites`);
            } else {
                failed++;
                console.log(`Pinterest Archive: Pin ${pinId} failed`);
            }

            // Small delay to avoid rate limiting
            await new Promise(resolve => setTimeout(resolve, 300));
        }

        return {
            success: true,
            added: added,
            failed: failed,
            total: pinIds.length
        };
    }


})();
