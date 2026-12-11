const BATCH_SIZE = 50;
const GAP = 16;
const MIN_COL_WIDTH = 236;

let allPins = [];
let offset = 0;
let loading = false;
let hasMore = true;
let totalPins = 0;
let columns = 0;
let columnHeights = [];
let renderedCount = 0;
let imageHeights = new Map();
let currentSort = 'newest';
let showDeleted = false;
//: Grows with every reset of the gallery, so a batch fetched for an earlier order is dropped
let requestId = 0;

// Footer height per card, measured once when the card enters the DOM: a pin saved from
// another site shows its host as a pill, so the footer is not the old fixed 50px.
const cardFooterHeights = new WeakMap();

const masonry = document.getElementById('masonry');
const sentinel = document.getElementById('sentinel');
const loadingEl = document.getElementById('loading');
const statsEl = document.getElementById('stats');

function getColumnCount() {
    const containerWidth = masonry.parentElement.clientWidth;
    return Math.max(2, Math.floor((containerWidth + GAP) / (MIN_COL_WIDTH + GAP)));
}

function getColumnWidth() {
    const containerWidth = masonry.parentElement.clientWidth;
    const cols = getColumnCount();
    return (containerWidth - (cols - 1) * GAP) / cols;
}

//: Width of one card in `containerWidth` split into `cols`, never narrower than a gallery card.
function getColumnWidthFor(containerWidth, cols) {
    return Math.max(MIN_COL_WIDTH, (containerWidth - (cols - 1) * GAP) / cols);
}

function formatDate(timestamp) {
    if (!timestamp) return '';
    const date = new Date(timestamp * 1000);
    return date.toLocaleDateString('en-US', { 
        year: 'numeric', 
        month: 'short', 
        day: 'numeric' 
    });
}

function getShortestColumn() {
    let minHeight = Infinity;
    let minIndex = 0;
    for (let i = 0; i < columnHeights.length; i++) {
        if (columnHeights[i] < minHeight) {
            minHeight = columnHeights[i];
            minIndex = i;
        }
    }
    return minIndex;
}

// Carousel functionality (defined early for use in createPinCard)
let carouselIndex = 0;
let carouselLoading = false;
let swipeStartX = 0;
let swipeStartY = 0;
let swipeTracking = false;

// The gallery shows the whole archive on the main page and only the similar pins while a pin
// is open: the arrows and the counter then describe that list, not the archive.
let carouselList = () => allPins;
//: The pin the lightbox was last pointed at from the pin page, or null in the gallery: it
// says which list is the archive's and which is a pin page's.
let carouselPin = null;

function openCarousel(index) {
    carouselIndex = index;
    document.getElementById('carouselOverlay').classList.add('show');
    document.body.style.overflow = 'hidden';
    updateCarousel();
}

function hideCarousel() {
    document.getElementById('carouselOverlay').classList.remove('show');
    document.body.style.overflow = '';
    swipeTracking = false;
    lastTapAt = 0;
    resetZoom();
}

function updateCarousel() {
    const pins = carouselList();
    const pin = pins[carouselIndex];
    if (!pin) return;

    const img = document.getElementById('carouselImage');
    const counter = document.getElementById('carouselCounter');
    const link = document.getElementById('carouselLink');
    const prevBtn = document.getElementById('carouselPrev');
    const nextBtn = document.getElementById('carouselNext');

    // The next pin starts at its own size: the zoom of the previous one must not follow it
    resetZoom();

    img.classList.remove('loaded');
    img.src = pin.image_url;
    img.onload = () => img.classList.add('loaded');

    counter.textContent = `${carouselIndex + 1} / ${pins.length}`;
    link.href = pin.source_url || pin.pinterest_url;
    link.textContent = pin.source_url ? 'Open source ↗' : 'Open on Pinterest ↗';

    prevBtn.disabled = carouselIndex === 0;
    nextBtn.disabled = false;

    // Preload next image
    if (carouselIndex < pins.length - 1) {
        const nextImg = new Image();
        nextImg.src = pins[carouselIndex + 1].image_url;
    }

    // The pin page's own list continues the way the gallery's does: the archive's pages are
    // the gallery's job. The list holds the pin itself only when the big picture was clicked.
    if (carouselPin) {
        const mainOnly = pins.length === 1 && pins[0].pin_id === carouselPin;
        nextBtn.disabled = mainOnly && !similarHasMore;
        if (carouselIndex >= pins.length - 3) loadSimilarPage();
    }

    // Load more pins if near the end
    if (pins === allPins && carouselIndex >= allPins.length - 3 && hasMore && !carouselLoading) {
        loadMoreForCarousel();
    }
}

async function loadMoreForCarousel() {
    if (carouselLoading || !hasMore) return;
    carouselLoading = true;

    try {
        const response = await fetch(`/api/pins?offset=${offset}&limit=${BATCH_SIZE}&sort=${currentSort}&deleted=${showDeleted}&tag=${encodeURIComponent(currentTag)}`);
        const data = await response.json();

        totalPins = data.total;
        hasMore = data.has_more;
        offset += data.pins.length;

        allPins.push(...data.pins);
        statsEl.textContent = `${allPins.length} of ${totalPins} pins loaded`;

        // Update counter
        document.getElementById('carouselCounter').textContent = `${carouselIndex + 1} / ${totalPins}`;

        // Also render new pins in masonry
        layoutPins();
    } catch (error) {
        console.error('Error loading more pins:', error);
    } finally {
        carouselLoading = false;
    }
}

function carouselPrev() {
    if (carouselIndex > 0) {
        carouselIndex--;
        updateCarousel();
    }
}

function carouselNext() {
    const pins = carouselList();
    if (carouselIndex < pins.length - 1) {
        carouselIndex++;
        updateCarousel();
    } else if (carouselPin && similarHasMore) {
        loadSimilarPage().then(() => {
            if (carouselIndex < lastSimilar.length - 1) {
                carouselIndex++;
                updateCarousel();
            }
        });
    } else if (pins === allPins && hasMore) {
        loadMoreForCarousel().then(() => {
            if (carouselIndex < allPins.length - 1) {
                carouselIndex++;
                updateCarousel();
            }
        });
    }
}

// An image saved from another site shows its host instead of a numbered Pinterest pin id
function sourceHost(pin) {
    try {
        return new URL(pin.source_url).hostname.replace(/^www\./, '');
    } catch (error) {
        return pin.source_url;
    }
}

function createPinCard(pin, colWidth) {
    const card = document.createElement('div');
    card.className = 'pin-card';
    card.dataset.pinId = pin.pin_id;
    card.style.width = colWidth + 'px';

    const isWeb = Boolean(pin.source_url);

    // The image opens the gallery; the footer opens the pin itself, where its similar pins are
    const openBtn = document.createElement('button');
    openBtn.type = 'button';
    openBtn.className = 'pin-open';
    openBtn.title = 'View in gallery';
    // The footer button is the card's only tab stop: the image opens the same card's
    // lightbox with a mouse, and two stops in a row would be noise for a keyboard
    openBtn.tabIndex = -1;

    const img = document.createElement('img');
    img.dataset.src = pin.image_url;
    img.alt = isWeb ? `Image from ${sourceHost(pin)}` : `Pin ${pin.pin_id}`;
    img.loading = 'lazy';

    openBtn.appendChild(img);
    openBtn.onclick = () => {
        const index = carouselList().findIndex(p => p.pin_id === pin.pin_id);
        if (index > -1) openCarousel(index);
    };

    const info = document.createElement('button');
    info.type = 'button';
    info.className = 'pin-info';
    info.title = 'Open the pin and its similar images';
    info.onclick = (e) => {
        e.preventDefault();
        e.stopPropagation();
        openPin(pin.pin_id);
    };

    const idLine = document.createElement('div');
    idLine.className = isWeb ? 'pin-id pin-source' : 'pin-id';
    idLine.textContent = isWeb ? `🌐 ${sourceHost(pin)}` : pin.pin_id;
    if (isWeb) idLine.title = pin.source_url;

    const dateLine = document.createElement('div');
    dateLine.className = 'pin-date';
    dateLine.textContent = formatDate(pin.source_date);

    info.appendChild(idLine);
    info.appendChild(dateLine);

    const rating = parseInt(pin.rating) || 0;
    const isDeleted = pin.is_deleted;
    const ratingBadge = document.createElement('div');
    ratingBadge.className = 'rating-badge' + (isDeleted ? ' deleted' : '');
    
    let badgeContent = rating > 0 ? `❤️ ${rating}` : '🤍';
    if (isDeleted) {
        badgeContent += ' 🚫';
    }
    ratingBadge.innerHTML = badgeContent;
    ratingBadge.title = (rating > 0 ? `Saved ${rating + 1} times` : 'Saved once') + (isDeleted ? ' • Deleted from Pinterest' : '');

    const deleteBtn = document.createElement('button');
    deleteBtn.className = 'delete-btn';
    deleteBtn.innerHTML = '✕';
    deleteBtn.title = 'Delete from archive';
    deleteBtn.onclick = (e) => {
        e.preventDefault();
        e.stopPropagation();
        showDeleteModal(pin.pin_id);
    };

    const pinLink = document.createElement('a');
    pinLink.className = 'pin-link';
    pinLink.href = isWeb ? pin.source_url : pin.pinterest_url;
    pinLink.target = '_blank';
    pinLink.rel = 'noopener noreferrer';
    pinLink.title = isWeb ? 'Open the source page' : 'Open on Pinterest';
    pinLink.innerHTML = '↗';

    card.appendChild(openBtn);
    card.appendChild(ratingBadge);
    card.appendChild(deleteBtn);
    card.appendChild(pinLink);
    card.appendChild(info);

    return card;
}

function layoutPins() {
    // The gallery is hidden while a pin page is open, and a hidden container measures 0: laying
    // it out then packs every card into one column (see layoutGalleryWhenVisible).
    if (!masonry.offsetParent) return;

    const newColCount = getColumnCount();
    const colWidth = getColumnWidth();

    if (newColCount !== columns || renderedCount === 0) {
        columns = newColCount;
        columnHeights = new Array(columns).fill(0);
        renderedCount = 0;
        masonry.innerHTML = '';
    }

    const fragment = document.createDocumentFragment();

    for (let i = renderedCount; i < allPins.length; i++) {
        const pin = allPins[i];
        const card = createPinCard(pin, colWidth);
        
        const colIndex = getShortestColumn();
        const x = colIndex * (colWidth + GAP);
        const y = columnHeights[colIndex];

        card.style.transform = `translate(${x}px, ${y}px)`;
        card.style.opacity = '0';

        fragment.appendChild(card);

        const estimatedHeight = colWidth * 1.3 + 50;
        columnHeights[colIndex] += estimatedHeight + GAP;

        const img = card.querySelector('img');
        const cardRef = card;
        
        img.onload = function() {
            const actualHeight = this.naturalHeight * (colWidth / this.naturalWidth);
            imageHeights.set(pin.pin_id, actualHeight);
            relayoutSingleCard();
        };
        
        img.src = img.dataset.src;
        
        setTimeout(() => {
            cardRef.style.transition = 'opacity 0.3s ease';
            cardRef.style.opacity = '1';
        }, 50 + (i - renderedCount) * 20);
    }

    masonry.appendChild(fragment);

    // Batched read: a per-card measurement inside the layout loops would force a reflow
    // after every transform write
    masonry.querySelectorAll('.pin-card').forEach(card => {
        if (!cardFooterHeights.has(card)) {
            cardFooterHeights.set(card, card.querySelector('.pin-info').offsetHeight);
        }
    });

    renderedCount = allPins.length;
    
    const maxHeight = Math.max(...columnHeights);
    masonry.style.height = maxHeight + 'px';
}

function relayoutSingleCard() {
    const colWidth = getColumnWidth();
    
    columnHeights = new Array(columns).fill(0);
    
    const cards = masonry.querySelectorAll('.pin-card');
    cards.forEach((c, i) => {
        const pin = allPins[i];
        const height = imageHeights.get(pin.pin_id) || colWidth * 1.3;
        const cardHeight = height + (cardFooterHeights.get(c) || 50);
        
        const colIndex = getShortestColumn();
        const x = colIndex * (colWidth + GAP);
        const y = columnHeights[colIndex];
        
        c.style.transform = `translate(${x}px, ${y}px)`;
        columnHeights[colIndex] += cardHeight + GAP;
    });
    
    const maxHeight = Math.max(...columnHeights);
    masonry.style.height = maxHeight + 'px';
}

function fullRelayout() {
    const colWidth = getColumnWidth();
    columns = getColumnCount();
    columnHeights = new Array(columns).fill(0);
    
    const cards = masonry.querySelectorAll('.pin-card');
    cards.forEach((c, i) => {
        const pin = allPins[i];
        const height = imageHeights.get(pin.pin_id) || colWidth * 1.3;
        const cardHeight = height + (cardFooterHeights.get(c) || 50);
        
        c.style.width = colWidth + 'px';
        
        const colIndex = getShortestColumn();
        const x = colIndex * (colWidth + GAP);
        const y = columnHeights[colIndex];
        
        c.style.transform = `translate(${x}px, ${y}px)`;
        columnHeights[colIndex] += cardHeight + GAP;
    });
    
    const maxHeight = Math.max(...columnHeights);
    masonry.style.height = maxHeight + 'px';
}

async function loadPins() {
    if (loading || !hasMore) return;
    
    loading = true;
    loadingEl.style.display = 'block';
    const request = requestId;

    try {
        const response = await fetch(`/api/pins?offset=${offset}&limit=${BATCH_SIZE}&sort=${currentSort}&deleted=${showDeleted}&tag=${encodeURIComponent(currentTag)}`);
        const data = await response.json();

        // The order changed while this batch was in flight: it answers the old question
        if (request !== requestId) return;
        
        totalPins = data.total;
        hasMore = data.has_more;
        offset += data.pins.length;
        
        allPins.push(...data.pins);
        
        statsEl.textContent = `${allPins.length} of ${totalPins} pins loaded`;
        
        layoutPins();
        
    } catch (error) {
        console.error('Error loading pins:', error);
    } finally {
        // An abandoned batch must not unlock the flag for the one that replaced it
        if (request === requestId) loading = false;
        loadingEl.style.display = hasMore ? 'none' : 'none';
    }
}

const observer = new IntersectionObserver((entries) => {
    if (entries[0].isIntersecting && !loading && hasMore) {
        loadPins();
    }
}, { rootMargin: '500px' });

observer.observe(sentinel);

// The pin page's own flow: the next page of similar pins when its end comes into view, and
// nothing while the gallery is on screen. The sentinel sits at the top of the window when the
// pin page opens with nothing in it, so this fires at once; the guard in `loadSimilarPage`
// keeps that from asking for a page before the list is cleared.
const similarSentinel = document.getElementById('similarSentinel');
new IntersectionObserver((entries) => {
    if (entries[0].isIntersecting && openPinId) loadSimilarPage();
}, { rootMargin: '500px' }).observe(similarSentinel);

let resizeTimeout;
window.addEventListener('resize', () => {
    clearTimeout(resizeTimeout);
    resizeTimeout = setTimeout(() => {
        fullRelayout();
        // The pin page's masonry is measured in pixels, so it has to be rebuilt for a new width
        if (openPinId) {
            similarCards.forEach((card, i) => { similarHeights[i] = 0; });
            layoutSimilar();
        }
    }, 150);
});

// The gallery laid out for the width it has now: cards were packed while it was hidden, or
// its width changed since they were placed. `layoutPins` skips a hidden gallery on purpose,
// and an empty one - every pin loaded while the pin page hid it - is refilled here.
function layoutGalleryWhenVisible() {
    if (!masonry.offsetParent) return;
    columns = getColumnCount();
    columnHeights = new Array(columns).fill(0);
    renderedCount = 0;
    if (!masonry.querySelector('.pin-card')) layoutPins();
    else fullRelayout();
}

// Header hide/show on scroll
const header = document.querySelector('header');
let lastScrollY = window.scrollY;
let ticking = false;

function updateHeader() {
    const currentScrollY = window.scrollY;
    
    if (currentScrollY > lastScrollY && currentScrollY > 80) {
        header.classList.add('hidden');
    } else {
        header.classList.remove('hidden');
    }
    
    lastScrollY = currentScrollY;
    ticking = false;
}

window.addEventListener('scroll', () => {
    if (!ticking) {
        requestAnimationFrame(updateHeader);
        ticking = true;
    }
}, { passive: true });

loadPins();

// Delete modal functionality
let pinToDelete = null;

function showDeleteModal(pinId) {
    pinToDelete = pinId;
    document.getElementById('deletePinId').textContent = pinId;
    document.getElementById('deleteFileCheckbox').checked = false;
    document.getElementById('deleteModal').classList.add('show');
}

function hideDeleteModal() {
    document.getElementById('deleteModal').classList.remove('show');
    pinToDelete = null;
}

async function confirmDelete() {
    if (!pinToDelete) return;

    const deleteFile = document.getElementById('deleteFileCheckbox').checked;
    const pinId = pinToDelete;

    // Close first and put it back only on failure: a dialog left open over a pin that is
    // already gone reads as a delete that did not happen
    hideDeleteModal();
    const checkbox = document.getElementById('deleteFileCheckbox');
    try {
        const response = await fetch(`/api/pins/${pinId}?delete_file=${deleteFile}`, {
            method: 'DELETE',
            headers: { 'X-PinSaver-Request': '1' }
        });

        if (!response.ok) {
            throw new Error(`Failed to delete pin (${response.status})`);
        }

        // Remove card from DOM
        const card = document.querySelector(`.pin-card[data-pin-id="${pinId}"]`);
        if (card) {
            card.style.transition = 'opacity 0.3s, transform 0.3s';
            card.style.opacity = '0';
            card.style.transform += ' scale(0.8)';
            setTimeout(() => {
                card.remove();
                // Update allPins array
                const index = allPins.findIndex(p => p.pin_id === pinId);
                if (index > -1) {
                    allPins.splice(index, 1);
                    totalPins--;
                    renderedCount--;
                    statsEl.textContent = `${allPins.length} of ${totalPins} pins loaded`;
                }
                fullRelayout();
            }, 300);
        }
    } catch (error) {
        console.error('Error deleting pin:', error);
        // The dialog comes back with the same pin, so the reader can try again
        showDeleteModal(pinId);
        checkbox.checked = deleteFile;
        alert('Failed to delete pin: ' + error.message);
    }
}

// Close modal on overlay click
document.getElementById('deleteModal').addEventListener('click', (e) => {
    if (e.target.id === 'deleteModal') {
        hideDeleteModal();
    }
});

// Close modal on Escape key
document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
        hideDeleteModal();
        hideCarousel();
        // Escape also leaves the pin page, like closing it in the browser without going
        // back: the gallery is still underneath, so nothing has to be fetched again
        if (openPinId) closePin();
    }
});

// Carousel keyboard navigation
document.addEventListener('keydown', (e) => {
    if (!document.getElementById('carouselOverlay').classList.contains('show')) return;
    
    if (e.key === 'ArrowLeft') {
        carouselPrev();
    } else if (e.key === 'ArrowRight') {
        carouselNext();
    }
});

// Touch gestures in the gallery. A horizontal drag at the normal size moves to the previous
// or next pin (the arrows are hidden there, so the image keeps the whole window). Two
// fingers zoom the image itself, the way a web lightbox does, and one finger pans it while
// it is larger than the window; the swipe only navigates at 1x.
const SWIPE_THRESHOLD = 60;
const SWIPE_SLOP = 12;
const ZOOM_MAX = 4;
const ZOOM_DOUBLE_TAP = 2.5;
const TAP_MAX_MS = 300;
const DOUBLE_TAP_MS = 300;

let zoomScale = 1;
let zoomX = 0;
let zoomY = 0;

let pinchStartDistance = 0;
let pinchStartScale = 1;
let pinchStartX = 0;
let pinchStartY = 0;
let pinchStartMidX = 0;
let pinchStartMidY = 0;

let panTracking = false;
let panStartX = 0;
let panStartY = 0;
let panOriginX = 0;
let panOriginY = 0;

let gestureStartAt = 0;
let lastTapAt = 0;
let zoomGestureAt = 0;

function carouselImage() {
    return document.getElementById('carouselImage');
}

function applyZoom() {
    carouselImage().style.transform = zoomScale > 1
        ? `translate(${zoomX}px, ${zoomY}px) scale(${zoomScale})`
        : '';
}

function resetZoom() {
    zoomScale = 1;
    zoomX = 0;
    zoomY = 0;
    pinchStartDistance = 0;
    panTracking = false;
    applyZoom();
}

// Keep the image inside the window: while it is larger than the window it may be panned,
// otherwise it stays centred.
function clampZoom() {
    const img = carouselImage();
    const wrapper = img.parentElement;
    const maxX = Math.max(0, (img.clientWidth * zoomScale - wrapper.clientWidth) / 2);
    const maxY = Math.max(0, (img.clientHeight * zoomScale - wrapper.clientHeight) / 2);

    zoomX = Math.min(maxX, Math.max(-maxX, zoomX));
    zoomY = Math.min(maxY, Math.max(-maxY, zoomY));
}

// Scale around the point under the fingers (or under the double tap): the image point at
// the offset c from the centre has to stay at c, so the translation follows the ratio.
function zoomTo(scale, clientX, clientY) {
    const rect = carouselImage().parentElement.getBoundingClientRect();
    const ratio = scale / zoomScale;
    const cx = clientX - (rect.left + rect.width / 2);
    const cy = clientY - (rect.top + rect.height / 2);

    zoomX = cx * (1 - ratio) + zoomX * ratio;
    zoomY = cy * (1 - ratio) + zoomY * ratio;
    zoomScale = scale;
    clampZoom();
    applyZoom();
    zoomGestureAt = Date.now();
}

function touchDistance(a, b) {
    return Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);
}

function touchMidpoint(a, b) {
    const rect = carouselImage().parentElement.getBoundingClientRect();
    return {
        x: (a.clientX + b.clientX) / 2 - (rect.left + rect.width / 2),
        y: (a.clientY + b.clientY) / 2 - (rect.top + rect.height / 2)
    };
}

function pinchMove(e) {
    const distance = touchDistance(e.touches[0], e.touches[1]);
    if (!pinchStartDistance || !distance) return;

    const scale = Math.min(ZOOM_MAX, Math.max(1, pinchStartScale * distance / pinchStartDistance));
    const mid = touchMidpoint(e.touches[0], e.touches[1]);
    const ratio = scale / pinchStartScale;

    // The point that was between the fingers stays between them, and the midpoint itself
    // moves the image, so a two-finger drag pans it while it zooms
    zoomX = mid.x - ratio * pinchStartMidX + ratio * pinchStartX;
    zoomY = mid.y - ratio * pinchStartMidY + ratio * pinchStartY;
    zoomScale = scale;
    clampZoom();
    applyZoom();
    zoomGestureAt = Date.now();
}

// A double tap toggles the zoom, the way a web lightbox does; a single tap does nothing
// (the black area around the image still closes the gallery).
function handleTap(clientX, clientY) {
    if (Date.now() - gestureStartAt > TAP_MAX_MS) {
        lastTapAt = 0;
        return;
    }

    if (lastTapAt && Date.now() - lastTapAt < DOUBLE_TAP_MS) {
        lastTapAt = 0;
        zoomTo(zoomScale > 1 ? 1 : ZOOM_DOUBLE_TAP, clientX, clientY);
        return;
    }

    lastTapAt = Date.now();
}

function swipeStart(e) {
    gestureStartAt = Date.now();
    // A new touch starts a new gesture: the click it may produce belongs to it, not to the
    // pinch or pan that ended before
    zoomGestureAt = 0;

    if (e.target.closest('button, a')) {
        swipeTracking = false;
        panTracking = false;
        pinchStartDistance = 0;
        return;
    }

    if (e.touches.length === 2) {
        // Two fingers mean zoom, not navigation: the swipe is off, and the browser's own
        // zoom stays out of the way because the gallery has touch-action: none
        swipeTracking = false;
        panTracking = false;
        lastTapAt = 0;
        pinchStartDistance = touchDistance(e.touches[0], e.touches[1]);
        pinchStartScale = zoomScale;
        pinchStartX = zoomX;
        pinchStartY = zoomY;

        const mid = touchMidpoint(e.touches[0], e.touches[1]);
        pinchStartMidX = mid.x;
        pinchStartMidY = mid.y;
        return;
    }

    if (e.touches.length !== 1) {
        swipeTracking = false;
        panTracking = false;
        return;
    }

    if (zoomScale > 1) {
        // A zoomed image is panned with one finger; only a swipe at 1x changes the pin
        panTracking = true;
        swipeTracking = false;
        panStartX = e.touches[0].clientX;
        panStartY = e.touches[0].clientY;
        panOriginX = zoomX;
        panOriginY = zoomY;
        return;
    }

    panTracking = false;
    swipeStartX = e.touches[0].clientX;
    swipeStartY = e.touches[0].clientY;
    swipeTracking = true;
}

function swipeMove(e) {
    if (e.touches.length === 2 && pinchStartDistance) {
        e.preventDefault();
        pinchMove(e);
        return;
    }

    if (panTracking && e.touches.length === 1) {
        e.preventDefault();
        zoomX = panOriginX + e.touches[0].clientX - panStartX;
        zoomY = panOriginY + e.touches[0].clientY - panStartY;
        clampZoom();
        applyZoom();
        zoomGestureAt = Date.now();
        return;
    }

    if (!swipeTracking || e.touches.length !== 1) return;

    const dx = e.touches[0].clientX - swipeStartX;
    const dy = e.touches[0].clientY - swipeStartY;

    // A mostly horizontal drag belongs to the carousel, not to the browser's
    // back/forward gesture
    if (Math.abs(dx) > SWIPE_SLOP && Math.abs(dx) > Math.abs(dy)) {
        e.preventDefault();
    }
}

function swipeEnd(e) {
    const touch = e.changedTouches[0];

    if (pinchStartDistance) {
        // Lifting one finger ends the pinch; the one still down must not start a swipe
        pinchStartDistance = 0;
        swipeTracking = false;
        panTracking = false;
        if (zoomScale < 1.05) resetZoom();
        return;
    }

    if (panTracking) {
        panTracking = false;
        if (!touch) return;

        const dx = touch.clientX - panStartX;
        const dy = touch.clientY - panStartY;
        if (Math.abs(dx) < SWIPE_SLOP && Math.abs(dy) < SWIPE_SLOP) {
            handleTap(touch.clientX, touch.clientY);
        }
        return;
    }

    if (!swipeTracking) return;
    swipeTracking = false;
    if (!touch) return;

    const dx = touch.clientX - swipeStartX;
    const dy = touch.clientY - swipeStartY;

    if (Math.abs(dx) < SWIPE_SLOP && Math.abs(dy) < SWIPE_SLOP) {
        handleTap(touch.clientX, touch.clientY);
        return;
    }

    if (Math.abs(dx) < SWIPE_THRESHOLD || Math.abs(dx) <= Math.abs(dy)) return;
    lastTapAt = 0;
    if (dx < 0) {
        carouselNext();
    } else {
        carouselPrev();
    }
}

const carouselOverlay = document.getElementById('carouselOverlay');
carouselOverlay.addEventListener('touchstart', swipeStart, { passive: true });
carouselOverlay.addEventListener('touchmove', swipeMove, { passive: false });
carouselOverlay.addEventListener('touchend', swipeEnd);
carouselOverlay.addEventListener('touchcancel', () => {
    swipeTracking = false;
    panTracking = false;
    pinchStartDistance = 0;
    if (zoomScale < 1.05) resetZoom();
});

// Close carousel on overlay click (not on the image). A click the browser synthesizes at the
// end of a pinch or a pan must not close it; the next touch clears the flag, so a deliberate
// tap on the black area still closes the gallery.
carouselOverlay.addEventListener('click', (e) => {
    if (zoomGestureAt && Date.now() - zoomGestureAt < 500) return;
    if (e.target.id === 'carouselOverlay' ||
        e.target.classList.contains('carousel-container') ||
        e.target.classList.contains('carousel-image-wrapper')) {
        hideCarousel();
    }
});

// The worker lives at the root: one under /static/ could only control /static/, while the
// share target posts to /share
if ('serviceWorker' in navigator) {
    const scriptOf = registration =>
        (registration.active || registration.installing || registration.waiting || {}).scriptURL || '';

    // Drop the old /static/sw.js registration: it still controls /static/* and would keep
    // serving its own cached copies of the site's files. Unregistering does not clear its
    // cache, so the entries go too.
    navigator.serviceWorker.getRegistrations().then(registrations => {
        registrations
            .filter(registration => scriptOf(registration).endsWith('/static/sw.js'))
            .forEach(registration => registration.unregister());
    }).catch(err => console.log('Service Worker cleanup failed:', err));

    if (window.caches) {
        caches.keys()
            .then(names => names.filter(name => name.startsWith('pinsaver-'))
                .forEach(name => caches.delete(name)))
            .catch(err => console.log('Cache cleanup failed:', err));
    }

    navigator.serviceWorker.register('/sw.js')
        .then(reg => console.log('Service Worker registered'))
        .catch(err => console.log('Service Worker registration failed:', err));
}

// Build badge in the header: version links to the release tag, commit to the commit
async function loadBuildInfo() {
    try {
        const response = await fetch('/api/version');
        if (!response.ok) return;
        renderBuildInfo(await response.json());
    } catch (error) {
        console.log('Build info unavailable:', error);
    }
}

function renderBuildInfo(info) {
    const badge = document.getElementById('buildBadge');
    const versionLink = document.getElementById('buildVersion');
    const commitLink = document.getElementById('buildCommit');
    const commitSep = document.getElementById('buildCommitSep');
    if (!badge || !info || !info.version) return;

    versionLink.textContent = 'v' + info.version;
    versionLink.href = info.tag_url || `${info.repo_url}/releases/tag/v${info.version}`;
    versionLink.title = `Release ${info.tag || 'v' + info.version}`;

    if (info.commit) {
        commitLink.textContent = info.short + (info.dirty ? '*' : '');
        commitLink.href = info.commit_url;
        commitLink.title = [
            `commit ${info.short}`,
            info.commit_date ? info.commit_date.slice(0, 10) : null,
            info.dirty ? 'uncommitted changes' : null
        ].filter(Boolean).join(', ');
        commitLink.hidden = false;
        commitSep.hidden = false;
    }

    badge.hidden = false;
}

loadBuildInfo();

// Sort controls
function resetGallery() {
    allPins = [];
    offset = 0;
    hasMore = true;
    renderedCount = 0;
    columns = 0;
    columnHeights = [];
    imageHeights.clear();
    masonry.innerHTML = '';
    // A batch still in flight belongs to the old order (or to the old temporary directory in a
    // test): if it lands after this reset it is appended to the new list. Abandon it.
    requestId += 1;
    loading = false;

    loadPins();
}

function syncSortButtons() {
    document.querySelectorAll('.sort-btn:not(.deleted-btn)').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.sort === currentSort);
    });
    document.querySelector('.deleted-btn').classList.toggle('active', showDeleted);
}

function changeSort(newSort) {
    // The sort buttons belong to the gallery: choosing one leaves the pin page for the gallery
    // in that order, which is what a reader pressing them there expects
    if (openPinId) closePin();

    // Handle "deleted" as a filter toggle, not a sort
    if (newSort === 'deleted') {
        showDeleted = !showDeleted;
    } else {
        if (newSort === currentSort && !showDeleted) return;
        currentSort = newSort;
        showDeleted = false;
    }

    syncSortButtons();
    // The order lives in the address, so Back returns to the previous view of the gallery
    // and a copied link opens the same one
    replaceGalleryUrl();
    window.scrollTo(0, 0);
    resetGallery();
}

document.querySelectorAll('.sort-btn').forEach(btn => {
    btn.addEventListener('click', () => {
        changeSort(btn.dataset.sort);
    });
});

// Save a pin by pasting its link: the same resolver the phone's share sheet uses
const SAVE_LINK_MESSAGES = {
    not_a_pin_link: 'Not a pin link — paste something like https://www.pinterest.com/pin/<id>/ or https://pin.it/AbCdEf.',
    pin_not_found: 'Pinterest does not serve this pin anymore.',
    pinterest_unavailable: 'Pinterest is not answering — try again in a minute.',
    image_unavailable: 'Pinterest did not return an image for this pin.'
};

function setSaveLinkStatus(text, isError) {
    const status = document.getElementById('saveLinkStatus');
    if (!status) return;
    status.textContent = text || '';
    status.hidden = !text;
    status.classList.toggle('error', Boolean(isError));
}

async function saveLinkByUrl(event) {
    event.preventDefault();

    const input = document.getElementById('saveLinkInput');
    const button = document.getElementById('saveLinkButton');
    const url = input.value.trim();
    if (!url) return;

    button.disabled = true;
    setSaveLinkStatus('Saving…', false);

    try {
        const response = await fetch('/api/pins/resolve', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-PinSaver-Request': '1' },
            body: JSON.stringify({ url })
        });
        const data = await response.json().catch(() => ({}));

        if (!response.ok) {
            setSaveLinkStatus(SAVE_LINK_MESSAGES[data.detail] || 'Could not save this link.', true);
            return;
        }

        const size = data.size && data.size !== 'local' ? ` (${data.size})` : '';
        if (data.status === 'exists') {
            setSaveLinkStatus(`Already in the archive: pin ${data.pin_id}`, false);
        } else if (data.status === 'restored') {
            setSaveLinkStatus(`Restored pin ${data.pin_id} — it was marked deleted`, false);
        } else {
            setSaveLinkStatus(`Saved pin ${data.pin_id}${size}`, false);
            input.value = '';
        }

        // A new pin belongs at the top of "Newest"; other orders keep what the reader chose.
        if (currentSort === 'newest' && !showDeleted) {
            resetGallery();
        }
    } catch (error) {
        setSaveLinkStatus('Could not reach the server.', true);
    } finally {
        button.disabled = false;
    }
}

const saveLinkForm = document.getElementById('saveLinkForm');
if (saveLinkForm) {
    saveLinkForm.addEventListener('submit', saveLinkByUrl);
}

// Upload an image from this device: the bytes go straight to the server, so a link is optional
async function uploadImageFile(event) {
    const file = event.target.files && event.target.files[0];
    event.target.value = '';
    if (!file) return;

    const label = document.getElementById('saveFileLabel');
    label.classList.add('busy');
    setSaveLinkStatus('Uploading…', false);

    try {
        const response = await fetch('/api/pins/web/upload', {
            method: 'POST',
            headers: {
                'Content-Type': file.type || 'application/octet-stream',
                'X-PinSaver-Request': '1',
                // The server records where the image came from and refuses a save without any link:
                // the file name stands in for it
                'X-PinSaver-Page-Url': encodeURIComponent(`upload:${file.name}`)
            },
            body: file
        });
        const data = await response.json().catch(() => ({}));

        if (!response.ok) {
            const messages = {
                not_an_image: 'That file is not an image PinSaver can store.',
                invalid_url: 'That image could not be saved.'
            };
            setSaveLinkStatus(messages[data.detail] || 'Could not save this image.', true);
            return;
        }

        if (data.status === 'exists') {
            setSaveLinkStatus(`Already in the archive: pin ${data.pin_id}`, false);
        } else {
            setSaveLinkStatus(`Saved pin ${data.pin_id}`, false);
            if (currentSort === 'newest' && !showDeleted) resetGallery();
        }
    } catch (error) {
        setSaveLinkStatus('Could not reach the server.', true);
    } finally {
        label.classList.remove('busy');
    }
}

const saveFileInput = document.getElementById('saveFileInput');
if (saveFileInput) {
    saveFileInput.addEventListener('change', uploadImageFile);
}

// ---- tag filter --------------------------------------------------------------
// `?tag=<word>` shows the pins whose description has that word. One tag at a time, and the
// header says which: the cross clears it. Sorting, Deleted and paging keep working with it,
// because the filter travels to the server with every page request.

//: The colour of a tag, the same one its chip gets on a pin page.
function tagChipColours(text) {
    const colour = tagColor(text);
    return { bg: colour.bg, ink: colour.ink };
}

function showTagFilter() {
    const filter = document.getElementById('tagFilter');
    if (!filter) return;
    if (!currentTag) {
        filter.hidden = true;
        return;
    }
    const word = document.getElementById('tagFilterWord');
    const [field, value] = currentTag.includes(':') ? currentTag.split(':') : ['', currentTag];
    const colour = tagChipColours(value);
    filter.hidden = false;
    word.textContent = field ? `${value} (${field.replace('_', ' ')})` : `#${value}`;
    word.style.setProperty('--tag-bg', colour.bg);
    word.style.setProperty('--tag-ink', colour.ink);
}

function setTag(tag, replace) {
    const next = String(tag || '');
    if (next === currentTag) return;
    currentTag = next;
    showTagFilter();
    const params = galleryParams(currentSort, showDeleted);
    const url = window.location.pathname + (params.toString() ? '?' + params : '');
    if (replace) history.replaceState({ gallery: true }, '', url);
    else history.pushState({ gallery: true }, '', url);
    window.scrollTo(0, 0);
    resetGallery();
}

document.getElementById('tagFilterClear')?.addEventListener('click', () => setTag(''));

// ---- pin page ----------------------------------------------------------------
// `/?pin=<pin_id>&sort=<order>` opens one pin: the picture on the left, its similar images
// flowing to its right and below. The address changes with history.pushState, so Back returns
// to the gallery with its own sort, and a reload of a pin link opens the same pin.
const pinPage = document.getElementById('pinPage');
const pinLayout = document.querySelector('.pin-layout');
const pinMain = document.getElementById('pinMain');
const pinTags = document.getElementById('pinTags');
const similarGallery = document.getElementById('similarGrid');

let openPinId = null;
//: What the gallery looked like when the pin page opened: restored on Back.
let galleryScrollY = 0;
//: The pin page was opened from this gallery: Back returns there instead of reloading it.
let pinOpenedHere = false;

//: The one tag the gallery is filtered by, from `?tag=`: one at a time, empty for every pin.
let currentTag = '';

//: Every sort the gallery offers; the pin page carries it so returning keeps the order.
const SORTS = ['newest', 'oldest', 'top', 'random'];

function tagFromUrl() {
    return new URLSearchParams(window.location.search).get('tag') || '';
}

function sortFromUrl() {
    const params = new URLSearchParams(window.location.search);
    const sort = params.get('sort');
    return {
        sort: SORTS.includes(sort) ? sort : 'newest',
        deleted: params.get('deleted') === '1',
    };
}

//: The gallery's order as URL parameters: a shared or bookmarked link reopens the same view.
function galleryParams(sort, showDeleted) {
    const params = new URLSearchParams();
    if (sort !== 'newest') params.set('sort', sort);
    if (showDeleted) params.set('deleted', '1');
    if (currentTag) params.set('tag', currentTag);
    return params;
}

function replaceGalleryUrl() {
    const params = galleryParams(currentSort, showDeleted);
    history.replaceState({ gallery: true }, '', window.location.pathname + (params.toString() ? '?' + params : ''));
}

function pinUrl(pinId) {
    const url = new URL(window.location.href);
    if (pinId) {
        url.searchParams.set('pin', pinId);
        const params = galleryParams(currentSort, showDeleted);
        for (const [key, value] of params) url.searchParams.set(key, value);
        if (!params.has('sort')) url.searchParams.delete('sort');
        if (!params.has('deleted')) url.searchParams.delete('deleted');
    } else {
        url.searchParams.delete('pin');
    }
    return url.pathname + url.search + url.hash;
}

// An image saved from another site shows its host instead of a numbered Pinterest pin id
function openPin(pinId, replace) {
    if (openPinId === pinId) return;
    if (!openPinId) {
        galleryScrollY = window.scrollY;
        pinOpenedHere = true;
    }

    const url = pinUrl(pinId);
    if (replace) {
        history.replaceState({ pin: pinId }, '', url);
    } else {
        history.pushState({ pin: pinId }, '', url);
    }
    renderPinPage(pinId);
}

function closePin() {
    if (openPinId === null) return;
    openPinId = null;
    carouselList = () => allPins;
    carouselPin = null;
    pinPage.hidden = true;
    document.body.classList.remove('pin-open');
    // The gallery was hidden while the pin was open, so its cards were never laid out for the
    // width of the page: measure and pack them now that it is visible again
    if (typeof layoutGalleryWhenVisible === 'function') layoutGalleryWhenVisible();
}

function showGallery() {
    // Leaving the pin from the page itself goes Back rather than forward: the gallery entry
    // is already behind it, and Escape must not pile up entries. A link opened directly has
    // no gallery behind it, so it becomes the default gallery instead of a dead end.
    if (history.state && history.state.pin && pinOpenedHere) {
        history.back();
        return;
    }
    closePin();
    replaceGalleryUrl();
    window.scrollTo(0, 0);
}

// The tags of a pin as chips, in the order the tagger fills them: main categories, then the
// free words. Each value gets one dimmed colour, derived from the value itself, so the same
// category is the same colour on every pin and the row reads as a set of labels.
const TAG_COLORS = [
    { bg: '#e6ecef', ink: '#3d5a66' },
    { bg: '#edebe2', ink: '#635b3a' },
    { bg: '#e9e6ef', ink: '#4f4666' },
    { bg: '#e4edeb', ink: '#365b52' },
    { bg: '#f0e7e7', ink: '#6b4444' },
    { bg: '#e7edf2', ink: '#3a5570' },
    { bg: '#efeee1', ink: '#5f5c30' },
    { bg: '#ece7ef', ink: '#5a4463' }
];

function tagColor(text) {
    const value = String(text).toLowerCase();
    let hash = 0;
    for (let i = 0; i < value.length; i++) {
        hash = (hash * 31 + value.charCodeAt(i)) >>> 0;
    }
    return TAG_COLORS[hash % TAG_COLORS.length];
}

function tagChip(text, filter) {
    const chip = document.createElement(filter ? 'button' : 'span');
    if (filter) {
        chip.type = 'button';
        // Every chip is a filter of this archive: a free word, or a category as `field:value`.
        // The pin page is left behind, so Back returns there, not to a page of this filter
        chip.onclick = () => {
            const url = `/?tag=${encodeURIComponent(filter)}`;
            window.location.assign(url);
        };
        chip.title = `Show every pin with ${text}`;
    }
    chip.className = 'pin-tag';
    const colour = tagColor(text);
    chip.style.setProperty('--tag-bg', colour.bg);
    chip.style.setProperty('--tag-ink', colour.ink);
    chip.textContent = text;
    return chip;
}

function renderPinTags(tags) {
    pinTags.innerHTML = '';
    const chips = document.createElement('div');
    chips.className = 'pin-chips';
    pinTags.appendChild(chips);

    if (!tags) {
        pinTags.classList.add('pending');
        chips.textContent = 'Not described yet';
        return;
    }
    pinTags.classList.remove('pending');

    // The fixed categories are filters too: `field:value` is what the server understands,
    // the word is what the reader sees. A count is not a filter, so it is a label only.
    const values = [
        [tags.scene, `scene:${tags.scene}`],
        [tags.media_kind, `media_kind:${tags.media_kind}`],
        [tags.people_count ? `${tags.people_count} ${tags.people_count === 1 ? 'person' : 'people'}` : '', ''],
        [tags.pose !== 'none' ? tags.pose : '', `pose:${tags.pose}`],
        [tags.outfit_top, `outfit_top:${tags.outfit_top}`],
        [tags.outfit_bottom !== 'none' ? tags.outfit_bottom : '', `outfit_bottom:${tags.outfit_bottom}`],
        [tags.shoes !== 'none' ? tags.shoes : '', `shoes:${tags.shoes}`],
        [tags.outfit_layers ? `${tags.outfit_layers} layers` : '', `outfit_layers:${tags.outfit_layers}`],
    ];

    for (const [text, filter] of values) {
        if (text) chips.appendChild(tagChip(text, filter));
    }

    for (const text of tags.tags || []) {
        chips.appendChild(tagChip(text, text));
    }
}

function renderSimilarCard(item, index) {
    const card = document.createElement('div');
    card.className = 'pin-card';
    card.dataset.pinId = item.pin_id;
    card.dataset.fileId = item.file_id;

    const openBtn = document.createElement('button');
    openBtn.type = 'button';
    openBtn.className = 'pin-open';
    openBtn.title = 'View in gallery';
    openBtn.tabIndex = -1;

    const img = document.createElement('img');
    img.src = item.image_url;
    img.alt = `Similar pin ${item.pin_id}`;
    img.loading = 'lazy';
    openBtn.appendChild(img);
    // The index travels with the card: the list it opens in is the one the card was rendered
    // for, whatever a click on the big picture may have pointed the lightbox at since
    openBtn.onclick = () => {
        carouselList = () => lastSimilar;
        carouselPin = openPinId;
        openCarousel(index);
    };

    const info = document.createElement('button');
    info.type = 'button';
    info.className = 'pin-info';
    info.title = 'Open this pin and its similar images';
    info.onclick = (event) => {
        event.preventDefault();
        event.stopPropagation();
        openPin(item.pin_id);
    };
    const idLine = document.createElement('div');
    idLine.className = item.source_url ? 'pin-id pin-source' : 'pin-id';
    idLine.textContent = item.source_url ? `🌐 ${sourceHost(item)}` : item.pin_id;

    const dateLine = document.createElement('div');
    dateLine.className = 'pin-date';
    // Why this pin is in the list at all: its people first, then what the categories matched
    dateLine.textContent = item.why ? `✨ ${item.why}` : formatDate(item.source_date);
    if (item.person_match) dateLine.title = 'The faces match the pin';

    info.appendChild(idLine);
    info.appendChild(dateLine);

    card.appendChild(openBtn);
    card.appendChild(info);
    return card;
}

let pinPageToken = 0;
let lastSimilar = [];
//: The pin page's own pagination: how many neighbours are loaded and how many there are.
let similarHasMore = false;
let similarLoading = false;
//: What the server said about the ranking requests, for the profile below (`?perf=1`).
let similarTimings = [];

// ---- similar pins on the pin page ------------------------------------------------
// The gallery's masonry again, with its card size and its gaps.
//
// Wide page: the picture takes one column of the gallery's width and the cards fill the
// columns to the right of it (the grid in styles.css puts them there).
//
// Narrow page: there is no room for a card beside the picture, so the grid goes back to a
// single column and the picture takes the whole width - the cards then start right under it.
// Leaving the picture its card-sized column and a second column for the cards is what used to
// waste the whole left half of a phone screen.
//
// The widths are measured on this page, never on the gallery: the gallery is hidden while a
// pin is open (`display: none`), so its own measurements come back as 0.

//: The pin page's inner width: the layout box, already inside the page's padding.
function pinPageWidth() {
    return pinLayout.clientWidth;
}

// The gallery's own column rule, applied to this page: how many cards of the gallery's
// smallest width fit, and how wide each one then is.
function pinPageColumnWidth() {
    const width = pinPageWidth();
    const columns = Math.max(2, Math.floor((width + GAP) / (MIN_COL_WIDTH + GAP)));
    return Math.max(120, (width - (columns - 1) * GAP) / columns);
}

// Where the picture and the cards go: `beside` is false when there is no room for a card next
// to the picture, and then the picture takes the width of the page.
//
// Widths are floored on purpose: a card laid out at a fraction of a pixel more than its column
// holds is a horizontal scrollbar, and the page must never have one.
function pinPageLayout() {
    const pageWidth = Math.floor(pinPageWidth());
    const colWidth = Math.floor(pinPageColumnWidth());
    const room = pageWidth - (colWidth + GAP);
    if (room < Math.min(MIN_COL_WIDTH, pageWidth / 2)) {
        // Nothing beside the picture, so nothing to keep narrow: cards as wide as the page
        return { beside: false, colWidth: pageWidth, room: pageWidth };
    }
    return { beside: true, colWidth: colWidth, room: room };
}

// How many cards fit in `room`, rounded down so their last column cannot spill past it
function similarColumnCount(layout) {
    return Math.max(1, Math.floor((layout.room + GAP) / (layout.colWidth + GAP)));
}

// The grid's two states, then the room the cards measure their columns in. The cards are
// absolute, so the grid row that holds them has to be told their height, or the page would end
// at the picture and the cards would hang over whatever comes next.
function applySimilarLayout(layout, height) {
    pinLayout.classList.toggle('pin-layout--beside', layout.beside);
    if (layout.beside) pinLayout.style.setProperty('--pin-col', layout.colWidth + 'px');
    pinLayout.style.setProperty('--similar-h', `${height || 0}px`);
}

// The cards to come: a few empty slots laid out like real ones, so the area is never blank
// for the moment the ranking takes. They are replaced by the first page, whichever comes.
let similarSkeletons = [];

// A pin opened (or closing): nothing to place yet, but the grid already knows which shape to be
function resetSimilar() {
    hideSimilarSkeletons();
    similarGallery.innerHTML = '';
    similarGallery.style.height = '0px';
    applySimilarLayout(pinPageLayout(), 0);
}

function showSimilarSkeletons(count = 6) {
    hideSimilarSkeletons();
    const layout = pinPageLayout();
    const colWidth = layout.colWidth;
    const columns = similarColumnCount(layout);
    const heights = new Array(columns).fill(0);

    for (let index = 0; index < count; index++) {
        const slot = document.createElement('div');
        slot.className = 'pin-card pin-card--loading';
        slot.style.width = colWidth + 'px';
        // Uneven heights: the placeholders read as a masonry, not as a table
        const height = Math.round(colWidth * (0.9 + ((index * 37) % 50) / 100));
        slot.style.height = height + 'px';
        let column = 0;
        for (let c = 1; c < columns; c++) {
            if (heights[c] < heights[column]) column = c;
        }
        slot.style.transform = `translate(${column * (colWidth + GAP)}px, ${heights[column]}px)`;
        heights[column] += height + GAP;
        similarGallery.appendChild(slot);
        similarSkeletons.push(slot);
    }
    const height = Math.max(0, ...heights);
    similarGallery.style.height = height + 'px';
    applySimilarLayout(layout, height);
}

function hideSimilarSkeletons() {
    for (const slot of similarSkeletons) slot.remove();
    similarSkeletons = [];
}

// The cards as they are on the page, in list order: re-placing them moves them, not rebuilds
// them, so a loaded picture is never thrown away and fetched again.
let similarCards = [];
let similarHeights = [];

function layoutSimilar() {
    const layout = pinPageLayout();
    const colWidth = layout.colWidth;
    const columns = similarColumnCount(layout);

    similarCards.forEach(card => { card.style.width = colWidth + 'px'; });

    // One batched read of every card height, then one batched write of every position
    const heights = new Array(columns).fill(0);
    const measured = similarCards.map((card, i) => {
        const image = card.querySelector('img');
        if (!similarHeights[i] && image.naturalWidth) {
            similarHeights[i] = image.naturalHeight * (colWidth / image.naturalWidth)
                + card.querySelector('.pin-info').offsetHeight;
        }
        return similarHeights[i] || colWidth * 1.3 + card.querySelector('.pin-info').offsetHeight;
    });

    similarCards.forEach((card, i) => {
        let column = 0;
        for (let c = 1; c < columns; c++) {
            if (heights[c] < heights[column]) column = c;
        }
        card.style.transform = `translate(${column * (colWidth + GAP)}px, ${heights[column]}px)`;
        heights[column] += measured[i] + GAP;
    });

    const height = Math.max(0, ...heights);
    similarGallery.style.height = height + 'px';
    applySimilarLayout(layout, height);
}

// A card's picture arrived: its real height replaces the guess, and the cards move
function similarImageLoaded(card, index) {
    similarHeights[index] = 0;
    layoutSimilar();
    card.style.opacity = '1';
}

// One page of neighbours, appended to the list the carousel walks and to the page
async function loadSimilarPage() {
    if (similarLoading || !similarHasMore || openPinId === null) return;
    similarLoading = true;
    const token = pinPageToken;

    let data;
    try {
        const response = await fetch(
            `/api/pins/${encodeURIComponent(openPinId)}/similar?offset=${lastSimilar.length}&limit=${BATCH_SIZE}`
        );
        if (!response.ok) throw new Error(`similar ${response.status}`);
        data = await response.json();
        // The server says where the time went (X-Similar-Timing); keep it for the profile
        const timing = response.headers.get('X-Similar-Timing');
        if (timing) similarTimings.push({ url: response.url, timing });
    } catch (error) {
        similarHasMore = false;
        hideSimilarSkeletons();
        return;
    } finally {
        similarLoading = false;
    }
    // Another pin was opened meanwhile, or this one was closed
    if (token !== pinPageToken) return;

    hideSimilarSkeletons();
    const items = data.similar;
    similarHasMore = data.has_more;
    const firstIndex = lastSimilar.length;
    lastSimilar.push(...items);

    const colWidth = pinPageColumnWidth();
    for (const [offset, item] of items.entries()) {
        const index = firstIndex + offset;
        const card = renderSimilarCard(item, index);
        card.style.width = colWidth + 'px';
        card.style.transform = 'translate(0, 0)';
        card.style.opacity = '0';
        similarGallery.appendChild(card);
        similarCards.push(card);
        similarHeights.push(0);

        const image = card.querySelector('img');
        const loaded = () => {
            card.style.transition = 'opacity 0.3s ease';
            similarImageLoaded(card, index);
        };
        if (image.complete && image.naturalWidth) loaded();
        else image.addEventListener('load', loaded, { once: true });
    }
    layoutSimilar();
}

async function renderPinPage(pinId) {
    const token = ++pinPageToken;
    openPinId = pinId;

    pinPage.hidden = false;
    document.body.classList.add('pin-open');
    pinMain.innerHTML = '';
    pinTags.textContent = '';
    pinTags.classList.remove('pending');
    renderPinTags(undefined);
    lastSimilar = [];
    similarCards = [];
    similarHeights = [];
    similarHasMore = false;
    similarLoading = false;
    carouselList = () => lastSimilar;
    carouselPin = pinId;
    window.scrollTo(0, 0);

    // The picture's own size is known before the call returns, so it is laid out at the column's
    // width at once: without it the browser paints it at its full resolution for as long as the
    // request takes. The slots for the similar cards come with it: the ranking takes a moment.
    resetSimilar();
    showSimilarSkeletons();

    let data;
    try {
        const response = await fetch(`/api/pins/${encodeURIComponent(pinId)}`);
        if (!response.ok) throw new Error(`pin ${response.status}`);
        data = await response.json();
    } catch (error) {
        if (token !== pinPageToken) return;
        pinTags.classList.add('pending');
        pinTags.innerHTML = '';
        pinTags.textContent = 'This pin is not in the archive (anymore).';
        return;
    }
    if (token !== pinPageToken) return;

    const pin = data.pin;

    const image = document.createElement('img');
    image.className = 'pin-main-image';
    image.src = pin.image_url;
    image.alt = pin.source_url ? `Image from ${sourceHost(pin)}` : `Pin ${pin.pin_id}`;
    // The big picture keeps the lightbox habit: clicking it shows it full window
    image.onclick = () => {
        carouselList = () => [pin];
        carouselPin = pin.pin_id;
        openCarousel(0);
    };

    const meta = document.createElement('div');
    meta.className = 'pin-main-meta';

    const sourceLink = document.createElement('a');
    sourceLink.className = 'pin-main-source';
    sourceLink.href = pin.source_url || pin.pinterest_url;
    sourceLink.target = '_blank';
    sourceLink.rel = 'noopener noreferrer';
    sourceLink.textContent = pin.source_url ? `🌐 ${sourceHost(pin)}` : `Open on Pinterest ↗`;
    meta.appendChild(sourceLink);

    const dateLine = document.createElement('div');
    dateLine.className = 'pin-date';
    dateLine.textContent = formatDate(pin.source_date);
    meta.appendChild(dateLine);

    document.getElementById('pinBack').onclick = showGallery;
    document.getElementById('pinBack').hidden = false;

    pinMain.appendChild(image);
    pinMain.appendChild(meta);
    renderPinTags(data.tags);

    // The picture arrived: its height is what decides where a short row of cards ends and the
    // rest continue under it
    const relayout = () => layoutSimilar();
    if (image.complete) relayout();
    else image.addEventListener('load', relayout, { once: true });

    similarHasMore = true;
    await loadSimilarPage();
    // The first page fits in the window: the reader is already at the end of the flow
    if (similarHasMore && similarSentinel.getBoundingClientRect().top < window.innerHeight + 500) {
        await loadSimilarPage();
    }
    // Say it in the console too: a blank area with a heading is otherwise silent about why
    if (!lastSimilar.length) {
        console.warn('PinSaver: no similar pins returned for', pinId,
                     '— check /api/pins/<pin_id>/similar');
    }
}

// Keep the page in step with Back/Forward: the address decides what is on screen. A different
// sort in it means the reader went back to a gallery with another order, so that order comes
// back too.
function syncPinFromUrl() {
    const params = new URLSearchParams(window.location.search);
    const pinId = params.get('pin');
    const wanted = sortFromUrl();
    const wantedTag = tagFromUrl();
    const tagChanged = wantedTag !== currentTag;

    if (tagChanged) currentTag = wantedTag;
    showTagFilter();

    if (wanted.sort !== currentSort || wanted.deleted !== showDeleted || tagChanged) {
        currentSort = wanted.sort;
        showDeleted = wanted.deleted;
        syncSortButtons();
        // The order on the pin page changes which gallery waits behind it
        if (!pinId) resetGallery();
        else pinOpenedHere = true;
    }

    if (pinId && pinId !== openPinId) {
        renderPinPage(pinId);
    } else if (!pinId) {
        closePin();
        window.scrollTo(0, galleryScrollY);
    }
}

window.addEventListener('popstate', syncPinFromUrl);

// The gallery's order and the tag it is filtered by live in the URL: a link with ?sort=oldest
// opens in that order, ?tag=anime opens the pins with that word, and a pin link keeps both for
// the Return button.
const startSort = sortFromUrl();
const startParams = new URLSearchParams(window.location.search);
currentSort = startSort.sort;
showDeleted = startSort.deleted;
currentTag = tagFromUrl();
syncSortButtons();
showTagFilter();

// A pin link opens the pin page straight away, before the gallery has finished loading. It
// still has a gallery behind it: an order or a tag in the address loads that gallery under the
// pin, so going back never lands on a gallery with another view.
const startPinId = startParams.get('pin');
if (startPinId) {
    pinOpenedHere = Boolean(startParams.get('sort') || startParams.get('deleted')
                            || startParams.get('tag'));
    if (pinOpenedHere) {
        requestId += 1;
        resetGallery();
    }
    renderPinPage(startPinId);
}

// ---- load profiling ---------------------------------------------------------
// Open the site with ?perf=1 to record one line per page view into perf.jsonl: the
// browser's own queue/ttfb/download split for the page, every image and every API call,
// each with the Server-Timing header the answer carried. tools/perf_report.py reads it.
function perfSnapshot() {
    const ms = (value) => Math.round(value * 10) / 10;
    const navigation = performance.getEntriesByType('navigation')[0];

    const resources = performance.getEntriesByType('resource').map((entry) => {
        const url = new URL(entry.name);
        const kind = url.pathname === '/api/perf' ? null  // the measurement must not measure itself
            : url.pathname.startsWith('/images/') ? 'img'
            : url.pathname.startsWith('/api/') ? 'api'
            : url.pathname.startsWith('/static/') ? 'static' : null;
        if (!kind) return null;
        return {
            kind,
            url: url.pathname + url.search,
            wait: ms(entry.requestStart - entry.startTime),
            ttfb: ms(entry.responseStart - entry.requestStart),
            rx: ms(entry.responseEnd - entry.responseStart),
            bytes: entry.transferSize,
            srv: (entry.serverTiming || []).map((timing) => ms(timing.duration))
        };
    }).filter(Boolean);

    return {
        nav: navigation ? {
            ttfb: ms(navigation.responseStart),
            dom: ms(navigation.domContentLoadedEventEnd),
            load: ms(navigation.loadEventEnd),
            bytes: navigation.transferSize
        } : null,
        view: `${window.innerWidth}x${window.innerHeight}`,
        dpr: window.devicePixelRatio,
        pins: allPins.length,
        // The server's own phases of each ranking request: which part of "similar" costs
        similar: similarTimings.slice(),
        resources
    };
}

// Sent once after the first screen and again on the way out, only when more resources have
// been fetched since: scrolling a long gallery would otherwise go unrecorded.
let perfSentSize = 0;
let perfSentSimilar = 0;
function sendPerfSnapshot() {
    const snapshot = perfSnapshot();
    if (perfSentSize === snapshot.resources.length
        && perfSentSimilar === snapshot.similar.length) return;
    perfSentSize = snapshot.resources.length;
    perfSentSimilar = snapshot.similar.length;
    console.log('[perf]', snapshot);
    // keepalive: the second send happens while the page is going away
    fetch('/api/perf', {
        method: 'POST',
        keepalive: true,
        headers: { 'Content-Type': 'application/json', 'X-PinSaver-Request': '1' },
        body: JSON.stringify(snapshot)
    }).catch(() => {});
}

if (new URLSearchParams(window.location.search).get('perf') === '1') {
    window.addEventListener('load', () => setTimeout(sendPerfSnapshot, 3000));
    window.addEventListener('pagehide', sendPerfSnapshot);
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'hidden') sendPerfSnapshot();
    });
}
