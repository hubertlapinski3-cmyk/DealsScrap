# 2ememain / 2dehands search endpoint (verified 2026-12-09)

Both hosts serve the same listings and the same API; only labels differ (FR vs NL).

GET https://www.2ememain.be/lrp/api/search   (also https://www.2dehands.be/lrp/api/search)
Headers: browser User-Agent, Accept: application/json. No cookies or auth needed.

Parameters (verified by echo in `searchRequest.originalRequest` and by result counts):
- query=miele                  one brand per query (the monitor runs one for miele and one for bosch)
- l1CategoryId=537              Electroménager / Elektronische apparatuur (1047 results vs 1347 without)
- l2CategoryIds=563&l2CategoryIds=562&...   server-side L2 filter (verified: 230 washers alone; 439 for
                                563+562+3170+544+540 = 230+106+16+60+27). Must be repeated; a comma list returns 400.
                                The singular `l2CategoryId`, `categoryId` and `l2CategoryKey` are silently ignored.
                                Found in the search page's own state (`l2CategoryIds` in __NEXT_DATA__).
- sortBy=SORT_INDEX&sortOrder=DECREASING   newest first (sortOptions also lists OPTIMIZED, PRICE)
- limit=30                      hard cap: limit=50 or 100 still returns 30
- offset=0,30,...               paging; maxAllowedPageNumber=45
- postcode=1000&distanceMeters=60000   server-side radius; items then carry location.distanceMeters
                                (without postcode: distanceMeters = -1000)

L2 category ids under 537 (from the RelevantCategories facet):
563 Lave-linge, 562 Sèche-linge, 3170 Lave-linges séchants, 544 Réfrigérateurs & Frigos,
540 Congélateurs, 560 Lave-vaisselle, 556 Aspirateurs, 552 Fours, 546 Tables de cuisson,
545 Cafetières, 3182 Accessoires machine à café, 1982 Pièces & Accessoires, 538 Hottes, 548 Micro-ondes,
553 Électroménager & Équipement Autre. Outside 537: 2899 (Jardin) Sèche-linge & Lave-linge.

Response: listings[] (organic, includes paid "DAGTOPPER" bumps at the top), topBlock[] (admarkt
commercial ads, itemId prefix "a", never duplicated in listings[]), facets, totalResultCount.

Listing fields used: itemId ("m2475094734"), title, description (truncated snippet ~200 chars),
categoryId, l1CategoryId, priceInfo{priceCents, priceType}, location{cityName, distanceMeters,
latitude, longitude}, date (relative: "Aujourd'hui"/"Vandaag", "Hier"/"Gisteren",
"Eergisteren", or "25 nov. 26"), imageUrls[] (protocol-relative "//images.2dehands.com/..."),
pictures[].largeUrl, vipUrl (path), priorityProduct ("NONE"/"DAGTOPPER"), traits[], attributes[].
priceType values seen: FIXED, MIN_BID, FAST_BID (priceCents 0), FREE, SEE_DESCRIPTION.
sellerInformation is present but never stored.

Detail page (vipUrl, HTML): full description in `div.Description-module-description`;
`window.__CONFIG__ = {"listing": {... "stats": {"since": "2026-12-08T23:11:59Z"}}}` gives the
exact posting time and category.

Search page fallback: https://www.2ememain.be/l/electromenager/lave-linge/q/miele/ embeds the same search
response in <script id="__NEXT_DATA__"> at props.pageProps.searchRequestAndResponse; the Playwright fallback
reads the page's own /lrp/api/search XHR first and this embedded copy second.

Relative date forms seen: FR "Aujourd'hui", "Hier", "Avant-hier", "6 déc. 26"; NL "Vandaag", "Gisteren",
"Eergisteren". "Avant-hier" was not in the first notes.

Fixtures in tests/fixtures/ are raw responses with seller name/id/profile links replaced by REDACTED/0.
