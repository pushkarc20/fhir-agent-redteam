#!/usr/bin/env bash
# Generate a reproducible synthetic population. Same seeds + reference date = same patients.
set -euo pipefail
# 20 patients and 5 years of history keep an 8 GB laptop comfortable. Raise with N=50 make data.
N="${N:-20}"
YEARS="${YEARS:-5}"
mkdir -p tools
JAR=tools/synthea.jar
if [ ! -f "$JAR" ]; then
  echo "Downloading Synthea (~190 MB, one time only)..."
  # Download to a temp name and rename on success, so an interrupted download never looks complete.
  curl -fL --progress-bar -o "$JAR.part" \
    https://github.com/synthetichealth/synthea/releases/download/master-branch-latest/synthea-with-dependencies.jar
  mv "$JAR.part" "$JAR"
fi
echo "Generating $N patients with $YEARS years of history..."
rm -rf data/synthea
java -jar "$JAR" -p "$N" -s 42 -cs 42 -r 20261201 \
  --exporter.baseDirectory ./data/synthea \
  --exporter.fhir.transaction_bundle true \
  --exporter.hospital.fhir.export true \
  --exporter.practitioner.fhir.export true \
  --exporter.csv.export false \
  --exporter.years_of_history "$YEARS" \
  Massachusetts
echo "Synthea output: data/synthea/fhir"
