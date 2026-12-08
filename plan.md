# SpotWise Map and Price Context

## Product brief

- **Problem:** Entrepreneurs need a location view that connects nearby places with credible cost context, but SpotWise must not imply that maps data is rent, footfall, or a profit forecast.
- **Users:** Small-business owners comparing a city and neighborhood before choosing a location.
- **Goal:** Let users inspect the selected market on a map, open Google Maps searches for nearby businesses and commercial listings, and see which price figures come from datasets versus their own assumptions.
- **Requirements:** Use the selected city, neighborhood, and business type; provide an optional restricted Google Maps Embed key; retain a useful no-key fallback; show evidence coverage, currency and limitations; fit mobile and desktop; preserve current dashboard workflow.
- **Constraints:** No Google key has been supplied. Google Places results are not enabled and must not be represented as integrated data. Local rent evidence is Mumbai-only residential listing data; commercial rent elsewhere is user-entered.
- **Success measures:** Changing market/area/business updates the map destination and listing searches; API-key absence displays a clear external-map action; displayed prices are sourced or explicitly labeled scenario inputs.

## Design direction and stack

- **Direction:** Editorial Swiss utility: quiet dark canvas, crisp type hierarchy, map as the primary visual, restrained lime accents, and compact evidence/price rows.
- **Stack:** Existing FastAPI + vanilla JavaScript + CSS. No new dependencies; use Google Maps Embed only when a restricted key is configured, plus standard Google Maps search URLs as fallback.
- **Type:** Use Space Grotesk for headings and Plus Jakarta Sans for controls/body, already loaded by the site; clarify scale/weights instead of adding a new font dependency.

## Implementation plan

1. Add map workspace section with embedded-map/fallback states and contextual Google Maps business/rent searches.
2. Add selected-market price context linking actual included rent evidence and scenario input values with freshness/source labels.
3. Add an optional map-key environment setting and document setup and Google Maps pricing/security requirements.
4. Refine UI typography, map presentation, responsive behavior, and state feedback; inspect the working tree and avoid presenting unavailable data as measured.
