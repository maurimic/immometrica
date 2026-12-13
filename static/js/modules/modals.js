/**
 * ImmoMetrica - Modals Module
 * Handles Lightbox photo gallery, LOI & doc-checklist generator, API key settings & URL importer modal.
 */
window.immoModalsModule = {
  // Multi-Provider AI API Key State (OneProvider & Google Gemini gleichzeitig)
  activeAiProvider: 'oneprovider', // 'oneprovider' | 'gemini'
  oneproviderKeyInput: '',
  geminiKeyInput: '',
  configuredOneProviderMasked: '',
  configuredGeminiMasked: '',
  hasOneProviderKey: false,
  hasGeminiKey: false,
  showTokenPricing: false,

  geminiApiKey: localStorage.getItem('immometrica_gemini_api_key') || '',
  showApiKeyModal: false,
  apiKeyInput: '',
  apiKeySaving: false,
  apiKeyFeedback: null,
  hasServerApiKey: false,
  isOneProvider: true,
  oneproviderBalance: null,
  oneproviderBalanceFormatted: '',
  oneproviderCurrency: 'USD',
  refreshingBalance: false,
  pendingPropertyIdForAnalysis: null,

  get hasActiveApiKey() {
    if (this.activeAiProvider === 'oneprovider') return Boolean(this.hasOneProviderKey);
    if (this.activeAiProvider === 'gemini') return Boolean(this.hasGeminiKey || this.geminiApiKey);
    return Boolean(this.geminiApiKey || this.hasServerApiKey);
  },

  get headerApiKeyLabel() {
    if (this.activeAiProvider === 'oneprovider' && this.hasOneProviderKey) {
      return 'OneProvider: Aktiv';
    }
    if (this.activeAiProvider === 'gemini' && (this.hasGeminiKey || this.geminiApiKey)) {
      return 'Gemini: Aktiv';
    }
    return '🔑 KI API-Key';
  },

  // Photo Lightbox Modal State
  lightboxOpen: false,
  lightboxPhotos: [],
  lightboxIndex: 0,

  // Kaufangebot / Letter of Intent (LOI) & Unterlagen-Anfrage State
  offerData: {
    property: null,
    step: 'docs',
    buyerName: 'Max Mustermann',
    buyerEmail: 'investor@beispiel.de',
    buyerPhone: '+49 170 12345678',
    recipientEmail: '',
    offeredPrice: 0,
    originalPrice: 0,
    discount: 0,
    validDays: 14,
    docChecklist: [],
    docRequestSubject: '',
    docRequestText: '',
    loiText: ''
  },

  // URL Import Modal State
  urlImportModalOpen: false,
  importUrlInput: '',
  isImportingUrl: false,
  importError: '',

  // Deal Notes State
  newNoteText: '',
  isSavingNote: false,
  aiFollowupQuestion: '',
  aiFollowupMessages: [],
  aiFollowupLoading: false,
  aiFollowupError: '',
  isCopyingDossier: false,

  // ZVG Gutachten-PDF & Maximalgebot State
  zvgCustomBid: 0,
  zvgTargetYield: 7.5,
  zvgAssumedRights: 0,
  zvgBiddingCalc: null,
  isExtractingZvgPdf: false,
  isUpdatingZvgBid: false,
  zvgExtractError: '',
  _zvgBidTimer: null,

  async openApiKeyModal(pendingPropId = null) {
    this.pendingPropertyIdForAnalysis = pendingPropId;
    this.apiKeyFeedback = null;
    this.oneproviderKeyInput = '';
    this.geminiKeyInput = '';
    this.showApiKeyModal = true;
    await this.checkSavedApiKey();
    if (this.hasOneProviderKey) {
      this.refreshOneProviderBalance();
    }
    setTimeout(() => {
      if (window.refreshLucideIcons) window.refreshLucideIcons();
    }, 100);
  },

  async checkSavedApiKey() {
    try {
      const res = this.handleAuthResponse(await fetch('/api/settings/gemini-key'));
      if (!res.ok) return;
      const data = await res.json();
      this.hasServerApiKey = Boolean(data.has_key);
      this.activeAiProvider = data.active_provider || (data.is_oneprovider ? 'oneprovider' : 'gemini');
      this.isOneProvider = (this.activeAiProvider === 'oneprovider');

      if (data.oneprovider) {
        this.hasOneProviderKey = Boolean(data.oneprovider.has_key);
        this.configuredOneProviderMasked = data.oneprovider.masked_key || '';
      }
      if (data.gemini) {
        this.hasGeminiKey = Boolean(data.gemini.has_key);
        this.configuredGeminiMasked = data.gemini.masked_key || '';
      }
      if (this.hasServerApiKey) {
        localStorage.removeItem('immometrica_gemini_api_key');
        this.geminiApiKey = '';
      }
    } catch (e) {
      console.debug('Failed to check server API key status:', e);
    }
  },

  async selectActiveProvider(provider) {
    if (!['oneprovider', 'gemini'].includes(provider)) return;
    this.activeAiProvider = provider;
    this.isOneProvider = (provider === 'oneprovider');

    const hasKey = (provider === 'oneprovider') ? this.hasOneProviderKey : this.hasGeminiKey;
    if (hasKey) {
      try {
        const res = this.handleAuthResponse(await fetch('/api/settings/active-provider', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ active_provider: provider })
        }));
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.success) {
          if (typeof this.showToast === 'function') {
            this.showToast(data.message || `Aktiver Anbieter umgestellt auf ${provider}`, 'success');
          }
          if (provider === 'oneprovider') {
            this.refreshOneProviderBalance();
          }
        }
      } catch (err) {
        console.debug('Failed to set active provider:', err);
      }
    }
    setTimeout(() => { if (window.refreshLucideIcons) window.refreshLucideIcons(); }, 50);
  },

  async refreshOneProviderBalance() {
    this.refreshingBalance = true;
    try {
      const res = this.handleAuthResponse(await fetch('/api/settings/oneprovider-balance'));
      if (!res.ok) return;
      const data = await res.json();
      if (data.success) {
        this.oneproviderBalance = data.balance;
        this.oneproviderBalanceFormatted = data.formatted;
        this.oneproviderCurrency = data.currency || 'USD';
      }
    } catch (e) {
      console.debug('Failed to refresh OneProvider balance:', e);
    } finally {
      this.refreshingBalance = false;
      setTimeout(() => { if (window.refreshLucideIcons) window.refreshLucideIcons(); }, 50);
    }
  },

  async saveApiKey() {
    const oneVal = (this.oneproviderKeyInput || '').trim();
    const gemVal = (this.geminiKeyInput || '').trim();
    const legacyVal = (this.apiKeyInput || '').trim();

    if (!oneVal && !gemVal && !legacyVal && !this.hasOneProviderKey && !this.hasGeminiKey) {
      this.apiKeyFeedback = { type: 'error', text: 'Bitte gib mindestens einen API-Key (OneProvider oder Google Gemini) ein.' };
      return;
    }

    this.apiKeySaving = true;
    this.apiKeyFeedback = null;

    try {
      const payload = {
        active_provider: this.activeAiProvider
      };
      if (oneVal) payload.oneprovider_key = oneVal;
      if (gemVal) payload.gemini_key = gemVal;
      if (legacyVal && !oneVal && !gemVal) payload.api_key = legacyVal;

      const res = this.handleAuthResponse(await fetch('/api/settings/gemini-key', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      }));
      const data = await res.json().catch(() => ({}));

      if (res.ok && data.success) {
        localStorage.removeItem('immometrica_gemini_api_key');
        this.geminiApiKey = '';
        await this.checkSavedApiKey();
        this.oneproviderKeyInput = '';
        this.geminiKeyInput = '';
        this.apiKeyInput = '';

        if (this.hasOneProviderKey) {
          await this.refreshOneProviderBalance();
        }

        const balText = (this.activeAiProvider === 'oneprovider' && this.oneproviderBalanceFormatted) 
          ? ` (Guthaben: ${this.oneproviderBalanceFormatted})` : '';

        this.apiKeyFeedback = { 
          type: 'success', 
          text: (data.message || 'API-Key(s) erfolgreich gespeichert!') + balText 
        };

        if (typeof this.showToast === 'function') {
          this.showToast(data.message || 'KI API-Key Konfiguration erfolgreich aktualisiert!', 'success');
        }

        setTimeout(() => {
          this.showApiKeyModal = false;
          if (this.pendingPropertyIdForAnalysis) {
            const pId = this.pendingPropertyIdForAnalysis;
            this.pendingPropertyIdForAnalysis = null;
            this.triggerImageAnalysis(pId);
          }
        }, 900);
      } else {
        this.apiKeyFeedback = { type: 'error', text: data.detail || data.error || 'Fehler beim Validieren des API-Keys.' };
      }
    } catch (err) {
      this.apiKeyFeedback = { type: 'error', text: 'Netzwerkfehler: ' + err.message };
    } finally {
      this.apiKeySaving = false;
      setTimeout(() => { if (window.refreshLucideIcons) window.refreshLucideIcons(); }, 50);
    }
  },

  async removeKey(provider = 'all') {
    try {
      const url = provider === 'all' ? '/api/settings/gemini-key' : `/api/settings/gemini-key?provider=${provider}`;
      const res = this.handleAuthResponse(await fetch(url, { method: 'DELETE' }));
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      localStorage.removeItem('immometrica_gemini_api_key');
      this.geminiApiKey = '';
      await this.checkSavedApiKey();
      if (provider === 'oneprovider' || provider === 'all') {
        this.oneproviderKeyInput = '';
        this.configuredOneProviderMasked = '';
        this.oneproviderBalance = null;
        this.oneproviderBalanceFormatted = '';
      }
      if (provider === 'gemini' || provider === 'all') {
        this.geminiKeyInput = '';
        this.configuredGeminiMasked = '';
      }
      const label = provider === 'oneprovider' ? 'OneProvider-Key' : (provider === 'gemini' ? 'Gemini-Key' : 'API-Keys');
      this.apiKeyFeedback = { type: 'info', text: `${label} wurde entfernt.` };
      if (typeof this.showToast === 'function') {
        this.showToast(`${label} erfolgreich entfernt.`, 'info');
      }
    } catch (e) {
      console.debug('Failed to remove API key:', e);
    }
    setTimeout(() => { if (window.refreshLucideIcons) window.refreshLucideIcons(); }, 50);
  },

  async removeApiKey() {
    return this.removeKey('all');
  },

  isAiStagedPhoto(photo) {
    if (!photo) return false;
    if (photo.is_ai_generated) return true;
    const t = String(photo.tag || '').trim().toLowerCase();
    if (/ki-visualisierung|virtual staging|ki-generiert|ai-generated/i.test(t)) return true;
    const d = String(photo.description || '').trim();
    const fStr = Array.isArray(photo.findings) ? photo.findings.join(' ') : '';
    const cleaned = `${d} ${fStr}`.replace(
      /\b(?:kein(?:e[nmrs]?)?|nicht(?:\s+als)?|ohne)\s+(?:ein(?:e[nmrs]?)?\s+)?(?:virtual\s*staging|ki[-\s]?staging|staging[-\s]?foto\w*|ki[-\s]?visualisierung\w*|ki[-\s]?generiert\w*|ai[-\s]?generated|ai[-\s]?generiert\w*|fotomontage\w*|retuschiert\w*|einrichtungsbeispiel\w*|musterfoto\w*|symbolfoto\w*|symbolbild\w*|3d[-\s]?visualisierung\w*|visualisierung\w*)\b/gi,
      ' '
    );
    return /\b(?:ki[-\s]?generiert\w*|ai[-\s]?generated|ai[-\s]?generiert\w*|virtual\s*staging|virtuell\w*\s*(?:staging|möblier\w*|eingerichtet\w*|eingefügt\w*|visualisier\w*|küche\w*|einrichtung\w*)|digital\s*(?:möblier\w*|eingerichtet\w*|eingefügt\w*|bearbeitet\w*|staging)|home[\s-]?staging|einrichtungsbeispiel\w*|einrichtungsvorschlag|musterfoto\w*|symbolfoto\w*|symbolbild\w*|3d[-\s]?visualisierung\w*|ki[-\s]?visualisierung\w*|visualisierung\w*|fotomontage\w*|render(?:ing|s)?|retuschiert\w*|fiktiv\w*)\b/i.test(cleaned);
  },

  refinePhotoTag(tag, description, findings, isBlueprint = false) {
    const t = String(tag || '').trim();
    const d = String(description || '').trim().toLowerCase();
    const fStr = Array.isArray(findings) ? findings.join(' ').toLowerCase() : '';

    // 1. Grundrisse und Baupläne STRENG priorisieren (auch wenn versehentlich ein alter/falscher Tag hinterlegt war)
    if (isBlueprint || /grundriss|bauzeichnung|schnittzeichnung|architekturplan|aufteilungsplan|flächenberechnung|etagenplan|raumaufteilung|2d-grundriss|3d-grundriss|bauplan|wohnungsplan/i.test(d) || /grundriss|bauzeichnung|aufteilungsplan|raumaufteilung/i.test(fStr) || /grundriss|bauzeichnung|aufteilungsplan/i.test(t)) {
      return '📐 Bauzeichnung / Grundriss';
    }

    // 2. Bevorzuge bereits bereinigte Tags vom Python-Backend
    const genericTags = ['Objektansicht', 'Objektfoto', 'Foto aus Exposé-Galerie', '🛋️ Wohnbereich / Zimmer', '📷 Exposé-Foto', ''];
    if (t && !genericTags.includes(t)) {
      return t;
    }

    // 3. Schlanker Fallback für Altdaten ohne Backend-Bereinigung
    if (/unternehmenslogo|makler-einblend|werbefolie|marketinggrafik|kontaktdatenblatt|energieausweis/i.test(d)) {
      return '📄 Dokument / Info';
    }
    if (/fassade|außenansicht|gebäudeansicht|mehrfamilienhaus|straßenansicht|gebäudefront/i.test(d) && !/im wohnzimmer|im bad|in der küche/i.test(d)) {
      return '🏢 Fassade / Außenansicht';
    }
    if (/garten|innenhof|hinterhof|rasenfläche|außenanlagen/i.test(d)) {
      return '🌳 Garten / Hof / Außenanlagen';
    }
    if (/garage|stellplatz|tiefgarage|carport/i.test(d)) {
      return '🚗 Garage / Stellplatz';
    }
    if (/balkon|loggia|terrasse|dachterrasse/i.test(d) && !/wohn|schlaf/i.test(d.slice(0, 15))) {
      return '🌿 Balkon / Loggia';
    }
    if (/blick durch den flur|blick durch den offenen flur|wohnungsflur|flurbereich|dielenbereich/i.test(d) && !/duschkabine|badewanne|wand-wc/i.test(d)) {
      return '🚪 Flur / Eingangsbereich';
    }
    if (/badezimmer|duschbad|wannenbad|tageslichtbad|gäste-wc|wc|sanitär/i.test(d) && !/küche/i.test(d)) {
      return '🛁 Badezimmer & Sanitär';
    }
    if (/küche|einbauküche|ebk|küchenzeile/i.test(d) && !/bad/i.test(d)) {
      return '🍳 Küche / EBK';
    }
    if (/flur|diele|eingangsbereich|treppenhaus/i.test(d)) {
      return '🚪 Flur / Eingangsbereich';
    }
    if (/schlafzimmer|kinderzimmer|arbeitszimmer|gästezimmer/i.test(d)) {
      return '🛏️ Schlafzimmer / Zimmer';
    }
    if (/wohnzimmer|wohn- und ess|wohnraum|wohnstudio/i.test(d)) {
      return '🛋️ Wohnbereich / Wohnzimmer';
    }
    if (/keller|kellerabteil|abstellraum|speisekammer/i.test(d)) {
      return '📦 Keller / Abstellraum';
    }
    return t || '📷 Exposé-Foto';
  },

  openPhotoLightbox(photos, index = 0) {
    if (!photos || !photos.length) return;
    this.lightboxPhotos = photos.map((p, i) => ({
      index: p.index || (i + 1),
      url: String(p.url || '').replace('rule=$_1.AUTO', 'rule=$_59.AUTO'),
      tag: this.refinePhotoTag(p.tag, p.description, p.findings, p.is_blueprint),
      description: p.description || 'Keine detaillierte Beschreibung vorhanden.',
      quality_score: p.quality_score,
      is_blueprint: Boolean(p.is_blueprint),
      is_ai_generated: this.isAiStagedPhoto(p),
      findings: Array.isArray(p.findings) ? p.findings : [],
      width: p.width,
      height: p.height
    }));
    this.lightboxIndex = Math.max(0, Math.min(Number(index) || 0, this.lightboxPhotos.length - 1));
    this.lightboxOpen = true;
    setTimeout(() => {
      if (window.refreshLucideIcons) window.refreshLucideIcons();
    }, 40);
  },

  openMainPhotoLightbox(prop) {
    if (!prop) return;
    if (prop.image_analysis && Array.isArray(prop.image_analysis.analyzed_photos) && prop.image_analysis.analyzed_photos.length > 0) {
      this.openPhotoLightbox(prop.image_analysis.analyzed_photos, 0);
      return;
    }
    let rawGallery = [];
    if (Array.isArray(prop.gallery_images)) {
      rawGallery = prop.gallery_images;
    } else if (typeof prop.gallery_images === 'string' && prop.gallery_images.trim().startsWith('[')) {
      try {
        const parsed = JSON.parse(prop.gallery_images);
        if (Array.isArray(parsed)) rawGallery = parsed;
      } catch (e) {}
    }
    const cleanGallery = rawGallery.filter(u => u && !String(u).includes('images.unsplash.com/photo-1560448204-e02f11c3d0e2'));
    if (cleanGallery.length > 0) {
      this.openPhotoLightbox(cleanGallery.map((url, idx) => ({
        index: idx + 1,
        url,
        tag: prop.property_type || 'Exposé-Foto',
        description: `${prop.title || 'Immobilie'}${prop.address ? ` (${prop.address})` : ''} – Foto ${idx + 1} von ${cleanGallery.length}`,
        findings: []
      })), 0);
      return;
    }
    if (prop.image_url) {
      this.openPhotoLightbox([{
        index: 1,
        url: prop.image_url,
        tag: prop.property_type || 'Titelbild',
        description: prop.title + (prop.address ? ` (${prop.address})` : ''),
        findings: []
      }], 0);
    }
  },

  openPhotoByNumber(photoNum) {
    const photos = this.selectedProperty?.image_analysis?.analyzed_photos;
    if (!Array.isArray(photos) || !photos.length) return;
    const idx = photos.findIndex(p => Number(p.index) === Number(photoNum));
    this.openPhotoLightbox(photos, idx >= 0 ? idx : Math.max(0, Number(photoNum) - 1));
  },

  closePhotoLightbox() {
    this.lightboxOpen = false;
  },

  nextLightboxPhoto() {
    if (!this.lightboxPhotos.length) return;
    this.lightboxIndex = (this.lightboxIndex + 1) % this.lightboxPhotos.length;
  },

  prevLightboxPhoto() {
    if (!this.lightboxPhotos.length) return;
    this.lightboxIndex = (this.lightboxIndex - 1 + this.lightboxPhotos.length) % this.lightboxPhotos.length;
  },

  getCurrentLightboxPhoto() {
    if (!this.lightboxPhotos || !this.lightboxPhotos.length) return null;
    return this.lightboxPhotos[this.lightboxIndex] || null;
  },

  get currentLightboxPhoto() {
    return this.getCurrentLightboxPhoto();
  },

  openOfferModal(property, step = 'docs') {
    if (!property || !property.ai_analysis) return;
    const analysis = property.ai_analysis;
    const origPrice = Number(property.purchase_price) || 0;
    const targetPrice = Number(analysis.negotiation_target_price) || origPrice;
    const discount = origPrice - targetPrice;

    this.offerData.property = property;
    this.offerData.step = (step === 'loi') ? 'loi' : 'docs';
    this.offerData.originalPrice = origPrice;
    this.offerData.offeredPrice = targetPrice;
    this.offerData.discount = Math.max(0, discount);
    this.offerData.docChecklist = this.buildDocChecklist(property);

    // Nutze die vom Backend generierte Vorlage, falls vorhanden
    if (property.ai_analysis?.document_request?.subject) {
      this.offerData.docRequestSubject = property.ai_analysis.document_request.subject;
    }
    if (property.ai_analysis?.document_request?.email_text) {
      this.offerData.docRequestText = property.ai_analysis.document_request.email_text;
    } else {
      this.generateDocRequestEmail();
    }
    this.generateLoiText();
    this.offerModalOpen = true;
    setTimeout(() => {
      if (window.refreshLucideIcons) window.refreshLucideIcons();
    }, 50);
  },

  buildDocChecklist(prop) {
    // 1. Bevorzuge die vom Backend fertig generierte Unterlagen-Checkliste aus build_missing_documents_request
    const backendDocs = prop?.ai_analysis?.missing_documents 
      || prop?.ai_analysis?.doc_checklist 
      || prop?.missing_documents 
      || prop?.doc_checklist;

    if (Array.isArray(backendDocs) && backendDocs.length > 0) {
      return backendDocs.map(d => ({
        id: d.id,
        label: d.label,
        reason: d.reason,
        priority: d.priority || 'MEDIUM',
        checked: d.checked !== undefined ? Boolean(d.checked) : true,
        emailLine: d.emailLine || d.email_line || d.label
      }));
    }

    // 2. Schlanker Fallback für Altdaten ohne Backend-Checkliste
    const analysis = prop?.ai_analysis || {};
    const insights = analysis.insights || {};
    const metrics = analysis.metrics || {};
    const imgAnalysis = analysis.image_analysis || prop?.image_analysis || {};
    const propType = String(insights.corrected_property_type || prop?.property_type || '').toLowerCase();
    const isHouse = ['haus', 'mehrfamilien'].some(k => propType.includes(k)) && !propType.includes('wohnung');

    const docs = [];
    const isRented = Boolean(metrics.is_rented || prop?.is_rented || insights.is_rented);
    if (isRented) {
      docs.push({
        id: 'lease',
        label: 'Aktueller Mietvertrag & Ist-Kaltmiete (inkl. Nebenkosten & Kaution)',
        reason: 'Vertragsprüfung',
        priority: 'HIGH',
        checked: true,
        emailLine: 'Aktueller Mietvertrag (Nettokaltmiete, Betriebskostenvorauszahlung, Kaution)'
      });
    }

    if (!isHouse) {
      docs.push({
        id: 'hausgeld_plan',
        label: 'Wirtschaftsplan & letzte 2–3 Hausgeldabrechnungen',
        reason: 'Bewirtschaftung',
        priority: 'HIGH',
        checked: true,
        emailLine: 'Aktueller Wirtschaftsplan sowie die letzten 2–3 Hausgeldabrechnungen'
      });
      docs.push({
        id: 'weg_protocols',
        label: 'WEG-Protokolle (letzte 3 Jahre) & Stand Instandhaltungsrücklage',
        reason: 'WEG-Prüfung',
        priority: 'MEDIUM',
        checked: true,
        emailLine: 'Protokolle der letzten 3 Eigentümerversammlungen sowie Stand der Instandhaltungsrücklage'
      });
      docs.push({
        id: 'teilungserklaerung',
        label: 'Teilungserklärung, Aufteilungsplan & Grundbuchauszug',
        reason: 'Standard-Ankauf',
        priority: 'MEDIUM',
        checked: true,
        emailLine: 'Teilungserklärung inkl. Aufteilungsplan sowie ein aktueller Grundbuchauszug'
      });
    } else {
      docs.push({
        id: 'house_docs',
        label: 'Aktueller Grundbuchauszug, Flurkarte & Gebäudeversicherung',
        reason: 'Standard-Ankauf',
        priority: 'HIGH',
        checked: true,
        emailLine: 'Aktueller Grundbuchauszug, amtliche Flurkarte sowie Wohngebäudeversicherung'
      });
    }

    docs.push({
      id: 'energy_cert',
      label: 'Gültiger Energieausweis (§ 80 GEG)',
      reason: 'GEG-Check',
      priority: 'MEDIUM',
      checked: true,
      emailLine: 'Gültiger Energieausweis (Bedarfs- oder Verbrauchsausweis gemäß § 80 GEG)'
    });

    const hasBlueprint = (imgAnalysis.analyzed_photos || []).some(p => Boolean(p.is_blueprint));
    docs.push({
      id: 'floorplan',
      label: 'Maßstabsgerechter Grundriss & Wohnflächenberechnung',
      reason: hasBlueprint ? 'Bankenprüfung' : 'FEHLT IN GALERIE',
      priority: hasBlueprint ? 'LOW' : 'MEDIUM',
      checked: !hasBlueprint,
      emailLine: 'Maßstabsgerechter Grundriss sowie offizielle Wohnflächenberechnung'
    });

    return docs;
  },

  generateDocRequestEmail() {
    const prop = this.offerData.property;
    if (!prop) return;
    const loc = `${prop.postal_code || ''} ${prop.city || ''}`.trim();
    const selectedLines = (this.offerData.docChecklist || [])
      .filter(d => d.checked)
      .map((d, idx) => `${idx + 1}. ${d.emailLine || d.email_line || d.label}`)
      .join('\n');

    this.offerData.docRequestSubject = `Objektunterlagen & Vorabanfrage: ${prop.title}${loc ? ` (${loc})` : ''}`;
    this.offerData.docRequestText =
`Sehr geehrte Damen und Herren,

vielen Dank für Ihr Immobilienangebot „${prop.title}“${loc ? ` in ${loc}` : ''} (ca. ${this.formatNumber(prop.living_space, 0)} m² Wohnfläche, Angebotspreis ${this.formatCurrency(this.offerData.originalPrice)}).
Das Objekt passt sehr gut in mein Ankaufsprofil – eine entsprechende Finanzierungsbestätigung bzw. ein Eigenkapitalnachweis liegt bereits vor.

Bevor ich Ihnen im nächsten Schritt ein konkretes Kaufangebot (Letter of Intent) übermittle, bitte ich zur abschließenden kaufmännischen Prüfung vorab um Übersendung folgender noch offener Objektunterlagen:

${selectedLines || '- Alle wesentlichen Objekt-, Miet- und WEG-Unterlagen'}

Digitale Scans oder kurze Auskünfte per E-Mail genügen mir zunächst vollkommen. Nach Sichtung der Unterlagen komme ich sehr kurzfristig zwecks Besichtigung bzw. konkretem Kaufangebot auf Sie zu.

Vielen Dank vorab für Ihre Unterstützung!

Mit freundlichen Grüßen
${this.offerData.buyerName}
Telefon: ${this.offerData.buyerPhone}
E-Mail: ${this.offerData.buyerEmail}`;
  },

  syncOfferEmails() {
    this.generateDocRequestEmail();
    this.generateLoiText();
  },

  copyDocRequestEmail() {
    if (!this.offerData.docRequestText) return;
    const fullText = `Betreff: ${this.offerData.docRequestSubject}\n\n${this.offerData.docRequestText}`;
    this.safeCopyText(fullText, 'Unterlagen-Anfrage in die Zwischenablage kopiert!');
  },

  buildOfferMailtoHref(mode = 'docs') {
    const to = encodeURIComponent((this.offerData.recipientEmail || '').trim());
    if (mode === 'loi') {
      const subj = encodeURIComponent(`Verbindliches Kaufangebot (LOI): ${this.offerData.property?.title || 'Immobilie'}`);
      const body = encodeURIComponent(this.offerData.loiText || '');
      return `mailto:${to}?subject=${subj}&body=${body}`;
    }
    const subj = encodeURIComponent(this.offerData.docRequestSubject || 'Anfrage Objektunterlagen');
    const body = encodeURIComponent(this.offerData.docRequestText || '');
    return `mailto:${to}?subject=${subj}&body=${body}`;
  },

  generateLoiText() {
    const prop = this.offerData.property;
    if (!prop) return;
    const analysis = prop.ai_analysis || {};
    const capex = analysis.capex || { total_capex: 0, items: [] };
    const insights = analysis.insights || {};

    let reasonPoints = [];
    if (capex.total_capex > 0) {
      const topItems = (capex.items || []).slice(0, 3).map(i => i.title).join(', ');
      reasonPoints.push(`- Notwendiger Investitions- & Sanierungsbedarf (CaPEx ca. ${this.formatCurrency(capex.total_capex)} nach aktuellem Baukostenindex für ${topItems || 'Instandsetzungsmaßnahmen'})`);
    }
    if (insights.no_reserve_found) {
      reasonPoints.push('- Fehlende Instandhaltungsrücklage der Eigentümergemeinschaft (0 € Rücklage gebildet; akutes Sonderumlagenrisiko für das Gemeinschaftseigentum)');
    }
    if (insights.energy_class && ['F', 'G', 'H'].includes(insights.energy_class)) {
      reasonPoints.push(`- Gebäudeenergiegesetz (GEG) & Energieklasse ${insights.energy_class} (künftige Dämmpflichten & CO2-Kostenbeteiligung des Vermieters)`);
    }
    if (reasonPoints.length === 0) {
      reasonPoints.push('- Auswertung der aktuellen Marktpreisspanne und Zinskonditionen für vergleichbare Eigentumswohnungen in der Mikrolage');
    }

    this.offerData.loiText = 
`Sehr geehrte Damen und Herren,
sehr geehrte Eigentümer,

hiermit bekunde ich mein verbindliches Kaufinteresse (Letter of Intent) für Ihre Immobilie:

Objekt: ${prop.title}
Standort: ${prop.address || ''}, ${prop.postal_code || ''} ${prop.city}
Wohnfläche: ca. ${prop.living_space} m² (${prop.rooms || 2} Zimmer)

Angebotener Kaufpreis: ${this.formatCurrency(this.offerData.offeredPrice)}
(Angebotspreis im Inserat: ${this.formatCurrency(this.offerData.originalPrice)})

Begründung des Kaufpreisangebots:
Auf Basis unserer gründlichen kaufmännischen und bautechnischen Vorprüfung setzt sich dieses Angebot aus folgenden sachlichen Faktoren zusammen:
${reasonPoints.join('\n')}

Konditionen & Abwicklung:
1. Eine vorläufige Finanzierungsbestätigung bzw. ein Eigenkapitalnachweis liegt vor und kann unverzüglich übermittelt werden.
2. Ich bin bereit, den notariellen Kaufvertrag innerhalb von 14 bis 21 Werktagen nach Erhalt der vollständigen Objektunterlagen (Teilungserklärung, Grundbuchauszug, WEG-Protokolle) zu beurkunden.
3. Die Übergabe und Kaufpreiszahlung kann flexibel nach Absprache mit Ihnen erfolgen.

Dieses Angebot halte ich bis zum ${new Date(Date.now() + (this.offerData.validDays || 14) * 24 * 60 * 60 * 1000).toLocaleDateString('de-DE')} verbindlich aufrecht.

Ich freue mich über Ihre Rückmeldung und stehe für eine Besichtigung oder ein persönliches Abstimmungsgespräch sehr gerne zur Verfügung.

Mit freundlichen Grüßen
${this.offerData.buyerName}
Telefon: ${this.offerData.buyerPhone}
E-Mail: ${this.offerData.buyerEmail}`;
  },

  copyLoiText() {
    if (!this.offerData.loiText) return;
    this.safeCopyText(this.offerData.loiText, 'Kaufangebot (Letter of Intent) in die Zwischenablage kopiert!');
  },

  // 1-Klick Gutachten Drucken / PDF Export
  printAiReport(property) {
    window.print();
  },

  openUrlImportModal() {
    this.importUrlInput = '';
    this.importError = '';
    this.urlImportModalOpen = true;
    this.$nextTick(() => {
      if (window.refreshLucideIcons) window.refreshLucideIcons();
    });
  },

  async submitUrlImport() {
    const url = (this.importUrlInput || '').trim();
    if (!url || !/^https?:\/\//i.test(url)) {
      this.importError = 'Bitte gib eine gültige URL (http:// oder https://) ein.';
      return;
    }
    this.isImportingUrl = true;
    this.importError = '';
    try {
      const res = this.handleAuthResponse(await fetch('/api/properties/import-url', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url })
      }));
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || `Import fehlgeschlagen (${res.status})`);
      }
      this.urlImportModalOpen = false;
      this.importUrlInput = '';
      this.showToast(data.message || 'Exposé erfolgreich importiert und per KI analysiert!', 'success');
      await this.fetchProperties();
      await this.fetchBoard();
      if (data.property_id) {
        await this.openDetailModalById(data.property_id);
      }
    } catch (err) {
      this.importError = 'Fehler beim Importieren: ' + err.message;
      this.showToast(this.importError, 'error');
    } finally {
      this.isImportingUrl = false;
    }
  },

  categoryBadgeClass(score) {
    if (score === null || score === undefined || score === '') {
      return 'bg-slate-200 dark:bg-slate-700 text-slate-600 dark:text-slate-300';
    }
    return Number(score) >= 7.5
      ? 'bg-emerald-100 dark:bg-emerald-950 text-emerald-700 dark:text-emerald-300'
      : 'bg-amber-100 dark:bg-amber-950 text-amber-700 dark:text-amber-300';
  },

  formatCapexCategory(rawCategory) {
    const map = {
      bathroom: 'Bad & Sanitär',
      bath: 'Bad & Sanitär',
      kitchen: 'Küche & EBK',
      flooring: 'Böden & Beläge',
      floor: 'Böden & Beläge',
      windows: 'Fenster & Dämmung',
      window: 'Fenster & Dämmung',
      heating_electrics: 'Elektrik & Heizung',
      heating: 'Elektrik & Heizung',
      electrics: 'Elektrik & Heizung',
      walls_substance: 'Wände & Bausubstanz',
      walls: 'Wände & Bausubstanz',
      substance: 'Wände & Bausubstanz'
    };
    const raw = String(rawCategory || '').trim();
    const key = raw.toLowerCase().replace(/[\s,]+/g, '_');
    return map[raw.toLowerCase()] || map[key] || raw || 'Sonstiges';
  },

  async addPropertyNote() {
    if (!this.selectedProperty || !this.selectedProperty.id) return;
    const text = (this.newNoteText || '').trim();
    if (!text) {
      this.showToast('Bitte gib eine Notiz ein.', 'info');
      return;
    }
    this.isSavingNote = true;
    try {
      const res = this.handleAuthResponse(await fetch(`/api/properties/${this.selectedProperty.id}/notes`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ note: text })
      }));
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || `Notiz konnte nicht gespeichert werden (${res.status})`);
      }
      this.selectedProperty.notes = Array.isArray(data.notes) ? data.notes : (this.selectedProperty.notes || []);
      this.newNoteText = '';
      this.showToast('Notiz gespeichert.', 'success');
      this.$nextTick(() => {
        if (window.refreshLucideIcons) window.refreshLucideIcons();
      });
    } catch (err) {
      this.showToast('Fehler beim Speichern der Notiz: ' + err.message, 'error');
    } finally {
      this.isSavingNote = false;
    }
  },

  async copyAiDossier(property, download = false) {
    if (!property || !property.id || this.isCopyingDossier) return;
    this.isCopyingDossier = true;
    try {
      const res = this.handleAuthResponse(await fetch(`/api/properties/${property.id}/ai-dossier`));
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.markdown) {
        throw new Error(data.detail || `Dossier konnte nicht erstellt werden (${res.status})`);
      }
      if (download) {
        const blob = new Blob([data.markdown], { type: 'text/markdown;charset=utf-8' });
        const blobUrl = URL.createObjectURL(blob);
        const link = document.createElement('a');
        link.href = blobUrl;
        link.download = data.filename || `immometrica-dossier-${property.id}.md`;
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(blobUrl), 1500);
        this.showToast('KI-Objektdossier (.md) heruntergeladen!', 'success');
      } else {
        this.safeCopyText(
          data.markdown,
          'Komplettes KI-Dossier (inkl. Portal-Link & Exposé) kopiert – direkt in eine KI einfügbar!'
        );
      }
    } catch (err) {
      this.showToast('Export fehlgeschlagen: ' + err.message, 'error');
    } finally {
      this.isCopyingDossier = false;
    }
  },

  clearAiFollowupHistory() {
    this.aiFollowupMessages = [];
    this.aiFollowupError = '';
  },

  async submitAiFollowup(presetQuestion = null) {
    if (!this.selectedProperty || !this.selectedProperty.id || this.aiFollowupLoading) return;
    const rawQ = presetQuestion !== null ? presetQuestion : this.aiFollowupQuestion;
    const question = String(rawQ || '').trim();
    if (!question) {
      this.showToast('Bitte gib eine Rückfrage ein.', 'info');
      return;
    }

    const history = (this.aiFollowupMessages || [])
      .slice(-10)
      .map(m => ({ role: m.role, content: m.content }));

    this.aiFollowupMessages.push({
      id: `${Date.now()}-u`,
      role: 'user',
      content: question
    });
    if (presetQuestion === null) {
      this.aiFollowupQuestion = '';
    }
    this.aiFollowupLoading = true;
    this.aiFollowupError = '';

    try {
      const headers = { 'Content-Type': 'application/json' };
      if (this.geminiApiKey && this.geminiApiKey.trim() && !this.geminiApiKey.includes('...') && !this.geminiApiKey.includes('***')) {
        headers['X-Gemini-API-Key'] = this.geminiApiKey.trim();
      }
      const res = this.handleAuthResponse(await fetch(`/api/properties/${this.selectedProperty.id}/ai-followup`, {
        method: 'POST',
        headers,
        body: JSON.stringify({ question, history })
      }));
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || `KI-Rückfrage fehlgeschlagen (${res.status})`);
      }
      const tu = data.token_usage || {};
      const ce = data.cost_estimate || {};
      const costCents = ce.formatted_cents || '';
      const costTooltip = costCents
        ? `Geschätzte Kosten: ${costCents} (${tu.prompt_tokens || 0} Input + ${tu.candidates_tokens || 0} Output Tokens)`
        : '';
      this.aiFollowupMessages.push({
        id: `${Date.now()}-a`,
        role: 'assistant',
        content: data.answer || '',
        provider: data.ai_provider || '',
        model: data.model || '',
        tokens: tu.total_tokens || 0,
        costCents,
        costTooltip
      });
      if (this.isOneProvider) {
        this.refreshOneProviderBalance();
      }
      this.$nextTick(() => {
        if (window.refreshLucideIcons) window.refreshLucideIcons();
      });
    } catch (err) {
      this.aiFollowupError = err.message || 'Unbekannter Fehler bei der KI-Rückfrage.';
      this.showToast('KI-Rückfrage fehlgeschlagen: ' + this.aiFollowupError, 'error');
    } finally {
      this.aiFollowupLoading = false;
    }
  },

  formatFollowupMeta(msg) {
    if (!msg || !msg.provider) return '';
    const parts = [msg.provider];
    if (msg.tokens) {
      parts.push(`${Number(msg.tokens).toLocaleString('de-DE')} Tokens`);
    }
    if (msg.costCents) {
      parts.push(msg.costCents);
    }
    return parts.join(' • ');
  },

  _formatInlineMarkdown(escapedLine) {
    const codeSpans = [];
    let s = String(escapedLine || '').replace(/`([^`]+)`/g, (_, code) => {
      const idx = codeSpans.length;
      codeSpans.push(`<code class="px-1 py-0.5 rounded bg-slate-100 dark:bg-slate-800 border border-slate-200 dark:border-slate-700 text-[11px] font-mono text-indigo-700 dark:text-indigo-300">${code}</code>`);
      return `__INLINE_CODE_${idx}__`;
    });

    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, label, rawHref) => {
      const decodedHref = rawHref.replace(/&amp;/g, '&');
      const resolvedHref = this.resolvePortalUrl ? this.resolvePortalUrl(decodedHref) : this.safeHttpUrl(decodedHref);
      const safeHref = this.escapeHtml(resolvedHref);
      return `<a href="${safeHref}" target="_blank" rel="noopener noreferrer" class="text-sky-600 dark:text-sky-400 underline hover:text-sky-700 dark:hover:text-sky-300 font-medium">${label}</a>`;
    });

    s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong class="font-semibold text-slate-900 dark:text-white">$1</strong>');
    s = s.replace(/__([^_\n]+)__/g, '<strong class="font-semibold text-slate-900 dark:text-white">$1</strong>');
    s = s.replace(/(^|[^\w*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');

    codeSpans.forEach((html, idx) => {
      s = s.replace(`__INLINE_CODE_${idx}__`, html);
    });
    return s;
  },

  formatAiMarkdown(rawText) {
    if (!rawText) return '';
    const escaped = this.escapeHtml(String(rawText)).replace(/\r\n?/g, '\n');

    const codeBlocks = [];
    const withPlaceholders = escaped.replace(/```[^\n]*\n([\s\S]*?)```/g, (_, codeBody) => {
      const idx = codeBlocks.length;
      codeBlocks.push(`<pre class="my-2 p-2.5 rounded-lg bg-slate-100 dark:bg-slate-800 border border-slate-200 dark:border-slate-700 overflow-x-auto text-[11px] font-mono leading-snug"><code>${codeBody.replace(/\n$/, '')}</code></pre>`);
      return `\n__CODE_BLOCK_${idx}__\n`;
    });

    const lines = withPlaceholders.split('\n');
    const out = [];
    let listType = null;
    let paragraphLines = [];

    const flushParagraph = () => {
      if (paragraphLines.length > 0) {
        out.push(`<p class="leading-relaxed my-1">${paragraphLines.map(l => this._formatInlineMarkdown(l)).join('<br>')}</p>`);
        paragraphLines = [];
      }
    };
    const flushList = () => {
      if (listType) {
        out.push(listType === 'ul' ? '</ul>' : '</ol>');
        listType = null;
      }
    };

    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      const trimmed = line.trim();

      if (!trimmed) {
        flushParagraph();
        flushList();
        continue;
      }

      if (/^__CODE_BLOCK_\d+__$/.test(trimmed)) {
        flushParagraph();
        flushList();
        out.push(trimmed);
        continue;
      }

      // Markdown table block detection
      if (trimmed.startsWith('|') && trimmed.endsWith('|') && i + 1 < lines.length && /^\|[\s:|-]+\|$/.test(lines[i + 1].trim())) {
        flushParagraph();
        flushList();
        const parseCells = row => row.trim().slice(1, -1).split('|').map(c => this._formatInlineMarkdown(c.trim()));
        const headers = parseCells(trimmed);
        i += 1; // skip separator row
        const bodyRows = [];
        while (i + 1 < lines.length && lines[i + 1].trim().startsWith('|') && lines[i + 1].trim().endsWith('|')) {
          i += 1;
          bodyRows.push(parseCells(lines[i]));
        }
        const ths = headers.map(h => `<th class="px-2.5 py-1.5 text-left font-bold bg-slate-100 dark:bg-slate-800 border-b border-slate-200 dark:border-slate-700 text-slate-800 dark:text-slate-100">${h}</th>`).join('');
        const trs = bodyRows.map(cells => `<tr class="border-b border-slate-100 dark:border-slate-800 last:border-b-0">${cells.map(c => `<td class="px-2.5 py-1.5 text-slate-700 dark:text-slate-300 align-top">${c}</td>`).join('')}</tr>`).join('');
        out.push(`<div class="overflow-x-auto my-2 rounded-lg border border-slate-200 dark:border-slate-700"><table class="w-full text-[11px] border-collapse"><thead><tr>${ths}</tr></thead><tbody>${trs}</tbody></table></div>`);
        continue;
      }

      if (/^([-*_])\1{2,}$/.test(trimmed)) {
        flushParagraph();
        flushList();
        out.push('<hr class="my-2.5 border-slate-200 dark:border-slate-700">');
        continue;
      }

      const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
      if (hMatch) {
        flushParagraph();
        flushList();
        const lvl = hMatch[1].length;
        const inner = this._formatInlineMarkdown(hMatch[2]);
        if (lvl <= 2) {
          out.push(`<h4 class="text-[13px] font-bold text-slate-900 dark:text-white mt-3 mb-1 pb-1 border-b border-slate-100 dark:border-slate-800">${inner}</h4>`);
        } else {
          out.push(`<h5 class="text-xs font-bold text-slate-900 dark:text-white mt-2.5 mb-1">${inner}</h5>`);
        }
        continue;
      }

      if (trimmed.startsWith('&gt; ')) {
        flushParagraph();
        flushList();
        out.push(`<blockquote class="border-l-2 border-indigo-400 dark:border-indigo-500 pl-3 py-0.5 my-1.5 text-slate-600 dark:text-slate-300 italic">${this._formatInlineMarkdown(trimmed.slice(5))}</blockquote>`);
        continue;
      }

      const ulMatch = trimmed.match(/^[-*•]\s+(.+)$/);
      if (ulMatch) {
        flushParagraph();
        if (listType !== 'ul') {
          flushList();
          out.push('<ul class="list-disc pl-5 space-y-1 my-1.5">');
          listType = 'ul';
        }
        out.push(`<li class="leading-relaxed">${this._formatInlineMarkdown(ulMatch[1])}</li>`);
        continue;
      }

      const olMatch = trimmed.match(/^\d+[.)]\s+(.+)$/);
      if (olMatch) {
        flushParagraph();
        if (listType !== 'ol') {
          flushList();
          out.push('<ol class="list-decimal pl-5 space-y-1 my-1.5">');
          listType = 'ol';
        }
        out.push(`<li class="leading-relaxed">${this._formatInlineMarkdown(olMatch[1])}</li>`);
        continue;
      }

      flushList();
      paragraphLines.push(trimmed);
    }

    flushParagraph();
    flushList();

    let resultHtml = out.join('');
    codeBlocks.forEach((html, idx) => {
      resultHtml = resultHtml.replace(`__CODE_BLOCK_${idx}__`, html);
    });
    return resultHtml;
  },

  isZvgProperty(prop) {
    if (!prop) return false;
    const url = String(prop.portal_url || '').toLowerCase();
    return Boolean(prop.is_foreclosure || url.includes('zvg-portal.de') || url.includes('/api/properties/zvg-view'));
  },

  initZvgBiddingFromProperty(prop) {
    if (this._zvgBidTimer) {
      clearTimeout(this._zvgBidTimer);
      this._zvgBidTimer = null;
    }
    this.zvgExtractError = '';
    this.isExtractingZvgPdf = false;
    this.isUpdatingZvgBid = false;

    if (!this.isZvgProperty(prop)) {
      this.zvgBiddingCalc = null;
      this.zvgCustomBid = 0;
      this.zvgAssumedRights = 0;
      this.zvgTargetYield = 7.5;
      return;
    }

    const existing = prop.ai_analysis?.zvg_bidding || null;
    const zvgPdf = prop.ai_analysis?.zvg_gutachten || {};
    this.zvgBiddingCalc = existing;
    this.zvgTargetYield = Number(existing?.target_yield_percent || 7.5);
    this.zvgAssumedRights = Number(existing?.assumed_rights_value || 0);
    const initialBid = Number(
      existing?.evaluated_bid?.bid ||
      existing?.max_bid_recommended ||
      prop.purchase_price ||
      zvgPdf.verkehrswert_pdf ||
      prop.market_value ||
      0
    );
    this.zvgCustomBid = initialBid > 0 ? Math.round(initialBid) : 0;

    if (!existing && Number(prop.market_value || prop.purchase_price || 0) > 0) {
      this.recalculateZvgBidding(true);
    }
  },

  async extractZvgPdf(prop, forceRefresh = false) {
    if (!prop || !prop.id) return;
    this.isExtractingZvgPdf = true;
    this.zvgExtractError = '';
    try {
      const res = this.handleAuthResponse(await fetch(`/api/properties/${prop.id}/zvg-extract`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ force_refresh: Boolean(forceRefresh) })
      }));
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || `Gutachten-PDF konnte nicht ausgelesen werden (${res.status})`);
      }

      if (data.ai_audit) {
        prop.ai_analysis = data.ai_audit;
      }
      if (data.property_updates) {
        Object.assign(prop, data.property_updates);
      } else {
        if (Array.isArray(data.gallery_images) && data.gallery_images.length > 0) {
          prop.gallery_images = data.gallery_images;
        }
        if (data.image_url) {
          prop.image_url = data.image_url;
        }
      }

      if (this.selectedProperty && this.selectedProperty.id === prop.id) {
        if (data.ai_audit) {
          this.selectedProperty.ai_analysis = data.ai_audit;
        }
        if (data.property_updates) {
          Object.assign(this.selectedProperty, data.property_updates);
        }
      }

      const idx = this.properties.findIndex(p => p.id === prop.id);
      if (idx !== -1) {
        if (data.ai_audit) {
          this.properties[idx].ai_analysis = data.ai_audit;
        }
        if (data.property_updates) {
          Object.assign(this.properties[idx], data.property_updates);
        }
      }

      const nextBidding = data.zvg_bidding || data.ai_audit?.zvg_bidding || null;
      if (nextBidding) {
        this.zvgBiddingCalc = nextBidding;
        this.zvgTargetYield = Number(nextBidding.target_yield_percent || this.zvgTargetYield || 7.5);
        this.zvgAssumedRights = Number(nextBidding.assumed_rights_value || this.zvgAssumedRights || 0);
        const recBid = Number(nextBidding.evaluated_bid?.bid || nextBidding.max_bid_recommended || 0);
        if (recBid > 0) {
          this.zvgCustomBid = Math.round(recBid);
        }
      } else {
        await this.recalculateZvgBidding(true);
      }
    } catch (err) {
      console.error('ZVG PDF extraction failed:', err);
      this.zvgExtractError = err.message || 'Unbekannter Fehler bei der ZVG-PDF-Extraktion';
    } finally {
      this.isExtractingZvgPdf = false;
      setTimeout(() => { if (window.refreshLucideIcons) window.refreshLucideIcons(); }, 60);
    }
  },

  scheduleZvgBiddingRecalc() {
    if (this._zvgBidTimer) clearTimeout(this._zvgBidTimer);
    this._zvgBidTimer = setTimeout(() => {
      this.recalculateZvgBidding(true);
    }, 150);
  },

  async recalculateZvgBidding(immediate = false) {
    if (!immediate) {
      this.scheduleZvgBiddingRecalc();
      return;
    }
    const prop = this.selectedProperty;
    if (!prop || !this.isZvgProperty(prop)) return;
    const zvgPdf = prop.ai_analysis?.zvg_gutachten || {};
    const vw = Number(zvgPdf.verkehrswert_pdf || prop.market_value || prop.purchase_price || 0);
    if (vw <= 0) return;

    this.isUpdatingZvgBid = true;
    try {
      const monthlyRent = Number(
        zvgPdf.gutachter_miete_monat ||
        prop.expected_rent ||
        prop.current_rent ||
        prop.ai_analysis?.metrics?.expected_monthly_rent ||
        prop.ai_analysis?.metrics?.current_monthly_rent ||
        0
      );
      const capex = Number(
        prop.image_analysis?.total_visual_capex ||
        prop.ai_analysis?.capex?.total_capex ||
        0
      );
      const res = this.handleAuthResponse(await fetch('/api/calculator/zvg-bidding', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          verkehrswert: vw,
          monthly_rent: monthlyRent,
          capex_costs: capex,
          market_value: vw,
          assumed_rights_value: Number(this.zvgAssumedRights || 0),
          target_yield_percent: Number(this.zvgTargetYield || 7.5),
          no_interior_inspection: (zvgPdf.innenbesichtigung || '') === 'NONE',
          is_liquidation: Boolean(zvgPdf.is_liquidation),
          bodenwert: Number(zvgPdf.bodenwert || 0),
          state: prop.state || '',
          postal_code: prop.postal_code || '',
          city: prop.city || '',
          interest_rate: Number(prop.ai_analysis?.metrics?.applied_interest_rate || this.liveRates?.default_nominal_rate || 3.8),
          additional_costs_monthly: Number(prop.ai_analysis?.metrics?.additional_costs || 50),
          custom_bid: Number(this.zvgCustomBid || 0)
        })
      }));
      const data = await res.json().catch(() => null);
      if (res.ok && data) {
        this.zvgBiddingCalc = data;
        if (!this.zvgCustomBid && data.evaluated_bid?.bid) {
          this.zvgCustomBid = Math.round(Number(data.evaluated_bid.bid));
        }
        if (prop.ai_analysis) {
          prop.ai_analysis.zvg_bidding = data;
        }
      }
    } catch (err) {
      console.error('ZVG bidding recalc failed:', err);
    } finally {
      this.isUpdatingZvgBid = false;
    }
  },

  formatZvgZoneLabel(zone) {
    switch (zone) {
      case 'SECOND_AUCTION_ONLY':
        return 'Nur 2. Termin (< 50 %)';
      case 'CORRIDOR_50_70':
        return '50 %–70 % Korridor';
      case 'FIRST_AUCTION_VIABLE':
        return '1. Termin machbar (≥ 70 %)';
      default:
        return 'Richtwert aktiv';
    }
  },

  formatZvgZoneClass(zone) {
    switch (zone) {
      case 'SECOND_AUCTION_ONLY':
        return 'bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-300 border-amber-200 dark:border-amber-700';
      case 'CORRIDOR_50_70':
        return 'bg-indigo-100 text-indigo-800 dark:bg-indigo-900/40 dark:text-indigo-300 border-indigo-200 dark:border-indigo-700';
      case 'FIRST_AUCTION_VIABLE':
        return 'bg-emerald-100 text-emerald-800 dark:bg-emerald-900/40 dark:text-emerald-300 border-emerald-200 dark:border-emerald-700';
      default:
        return 'bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300 border-slate-200 dark:border-slate-700';
    }
  }
};
