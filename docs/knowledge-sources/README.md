# Maternal-health reference documents

Downloaded from official WHO and UNICEF publication links on 27 December 2026 for the proposed Enat care-guidance feature. All seven files were checked with `pdfinfo` and full-document `pdftotext` extraction. Page counts include covers and front matter, so they may differ from printed page numbers.

| Document | Date | PDF pages | Role |
| --- | --- | ---: | --- |
| [WHO recommendations on antenatal care for a positive pregnancy experience](who-antenatal-care-2016.pdf) ([official source](https://www.who.int/publications/i/item/9789241549912)) | 2016-11-28 | 172 | clinical guideline candidate |
| [WHO recommendations on maternal health: guidelines approved by the WHO Guidelines Review Committee, second edition](who-maternal-health-recommendations-2025.pdf) ([official source](https://www.who.int/publications/i/item/9789240080591)) | 2025-03-21 | 208 | clinical recommendations summary candidate |
| [WHO recommendations on maternal and newborn care for a positive postnatal experience](who-postnatal-care-2022.pdf) ([official source](https://www.who.int/publications/i/item/9789240045989)) | 2022-03-30 | 242 | clinical guideline candidate |
| [WHO antenatal care recommendations: nutritional interventions update, multiple micronutrient supplements during pregnancy](who-antenatal-multiple-micronutrient-update-2020.pdf) ([official source](https://www.who.int/publications/i/item/9789240007789)) | 2020-07-29 | 68 | clinical topic update candidate |
| [Digital adaptation kit for antenatal care: operational requirements for implementing WHO recommendations in digital systems](who-antenatal-digital-adaptation-kit-2021.pdf) ([official source](https://www.who.int/publications/i/item/9789240020306)) | 2021-02-17 | 98 | implementation reference |
| [Maternal nutrition: prevention of malnutrition in women before and during pregnancy and while breastfeeding](unicef-maternal-nutrition-programming-guidance-2022.pdf) ([official source](https://www.unicef.org/documents/programme-guidance-maternal-nutrition)) | 2022-01 | 64 | programme reference |
| [Counselling to improve maternal nutrition: considerations for programming with quality, equity and scale](unicef-maternal-nutrition-counselling-brief.pdf) ([official source](https://www.unicef.org/documents/programme-guidance-maternal-nutrition)) | 2022-01 | 16 | counselling programme reference |

## Source tracking

[`sources.json`](sources.json) records the official landing page, exact download URL, publication date, language, byte size, SHA-256 checksum, PDF page count, verification time, and review status for each file. The two UNICEF documents are dated January 2022 but use 2021 in their suggested citations.

This is a starter collection, not a complete or automatically current guideline library. The WHO 2016 ANC landing page links additional topic updates. The 2025 maternal-health PDF contains May 2025 corrigenda; these must be reconciled before chunking. Separately linked evidence annexes and digital-kit web annexes were not downloaded.

## Use in Enat

All entries have `approved_for_rag: false` until document scope, local applicability, recommendation updates, and reuse terms are reviewed. The digital adaptation kit is an implementation reference; UNICEF programming documents should not be treated as individual treatment protocols. This download does not alter application code or activate retrieval.

The original Ethiopian guideline remains at [`../../ANC-GUIDELINE_Feb-24-2022.pdf`](../../ANC-GUIDELINE_Feb-24-2022.pdf). Resolve conflicts with local guidance through clinical review and record the decision per recommendation.

All downloaded documents are English. Preserve original page/section citations and evaluate retrieval using Amharic questions; do not filter out English evidence merely because the question is Amharic. Keep any reviewed translations linked to the original document version.

Reuse and translation terms differ between publications. The manifest records notices found in each file; it does not grant a license or constitute completed permissions review.
