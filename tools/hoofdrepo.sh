#!/bin/sh
# Pakt de hoofdrepo (hhi/org.hhi.adlar-heatpump) uit op de vaste versie (releasetag) naar build/hoofdrepo,
# zodat generatoren en gouden tests altijd dezelfde bron gebruiken, los van de werkmap van de hoofdrepo.
# Gebruik vanuit de root van deze repo: sh tools/hoofdrepo.sh [pad-naar-clone] [versie]
set -e
SRC="${1:-../org.hhi.adlar-heatpump}"
VERSIE="${2:-$(cat tools/HOOFDREPO_VERSIE)}"
rm -rf build/hoofdrepo && mkdir -p build/hoofdrepo
git -C "$SRC" archive "$VERSIE" lib drivers .homeycompose locales package.json "docs/Heatpump specs/DPsettings2one.csv" \
  | tar -x -C build/hoofdrepo
patch -s -p1 -d build/hoofdrepo < tools/ventilator-hz.patch
patch -s -p1 -d build/hoofdrepo < tools/gemiddelde-cop.patch
patch -s -p1 -d build/hoofdrepo < tools/adaptieve-meldingen.patch
patch -s -p1 -d build/hoofdrepo < tools/prijsinvoer.patch
patch -s -p1 -d build/hoofdrepo < tools/warmte-en-gemiddelde.patch
patch -s -p1 -d build/hoofdrepo < tools/afgiftevertraging.patch
patch -s -p1 -d build/hoofdrepo < tools/gebouwinzichten.patch
patch -s -p1 -d build/hoofdrepo < tools/scop-per-uur.patch
patch -s -p1 -d build/hoofdrepo < tools/berekende-waarden.patch
echo "hoofdrepo $VERSIE uitgepakt in build/hoofdrepo"
