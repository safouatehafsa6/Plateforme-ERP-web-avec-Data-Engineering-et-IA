# Diagnostic non destructif du projet ERP — Revue superviseur
$ErrorActionPreference = "Continue"
$Root = (Get-Location).Path
$Out = Join-Path $Root "diagnostic_superviseur.txt"
$Lines = New-Object System.Collections.Generic.List[string]

function Add-Line([string]$Text) {
    $Lines.Add($Text)
    Write-Host $Text
}
function Section([string]$Name) {
    Add-Line ""
    Add-Line ("=" * 72)
    Add-Line $Name
    Add-Line ("=" * 72)
}
function Run-Check([string]$Label, [scriptblock]$Command) {
    Add-Line "`n--- $Label ---"
    try {
        $result = & $Command 2>&1 | Out-String
        if ([string]::IsNullOrWhiteSpace($result)) { $result = "(aucune sortie)" }
        Add-Line $result.TrimEnd()
    } catch {
        Add-Line ("ERREUR: " + $_.Exception.Message)
    }
}

Section "DIAGNOSTIC ERP — REVUE TECHNIQUE SUPERVISEUR"
Add-Line ("Date : " + (Get-Date -Format "yyyy-MM-dd HH:mm:ss"))
Add-Line ("Dossier : " + $Root)
Run-Check "Git — branche et état" { git status -sb }
Run-Check "Git — dernier commit" { git log -1 --oneline }
Run-Check "Docker — version" { docker --version; docker compose version }
Run-Check "Docker — services" { docker compose ps }
Run-Check "Docker — validation de configuration (sortie locale uniquement)" { docker compose config --quiet; if ($LASTEXITCODE -eq 0) { "Configuration Docker valide." } else { "Configuration Docker invalide (voir erreurs ci-dessus)." } }
Run-Check "Python" { python --version }
Run-Check "Node / npm" { node --version; npm --version }

Section "PRESENCE DES COMPOSANTS"
$Checks = @(
    @{ Name="IDP extraction"; Path="backend/app/services/idp_extraction.py" },
    @{ Name="IDP structuration"; Path="backend/app/services/idp_structuration.py" },
    @{ Name="IDP contrôles"; Path="backend/app/services/idp_controles.py" },
    @{ Name="IDP stockage"; Path="backend/app/services/idp_stockage.py" },
    @{ Name="IDP intégration Achats"; Path="backend/app/services/idp_integration.py" },
    @{ Name="Route IDP"; Path="backend/app/routers/idp.py" },
    @{ Name="Assistant IA"; Path="frontend/src/components/AssistantIA.jsx" },
    @{ Name="Interprétation commandes vocales"; Path="frontend/src/validation/commandesVocales.js" },
    @{ Name="Authentification"; Path="backend/app/routers/auth.py" },
    @{ Name="Configuration Docker"; Path="docker-compose.yml" }
)
foreach ($c in $Checks) {
    $exists = Test-Path (Join-Path $Root $c.Path)
    Add-Line ("{0,-38} {1}" -f $c.Name, $(if ($exists) { "PRESENT" } else { "ABSENT" }))
}

Section "CONTROLES BACKEND"
if (Test-Path ".\backend") {
    Push-Location ".\backend"
    Run-Check "Compilation Python (compileall)" { python -m compileall -q app; if ($LASTEXITCODE -eq 0) { "Compilation OK." } else { "Erreurs de compilation détectées." } }
    Run-Check "Tests pytest (si installés)" { python -m pytest -q; if ($LASTEXITCODE -eq 0) { "pytest terminé." } else { "pytest absent, tests en échec ou dépendances manquantes — examiner la sortie." } }
    Pop-Location
} else { Add-Line "Dossier backend absent." }

Section "CONTROLES FRONTEND"
if ((Test-Path ".\frontend\package.json") -and (Test-Path ".\frontend\node_modules")) {
    Push-Location ".\frontend"
    Run-Check "Build Vite" { npm run build }
    Pop-Location
} elseif (Test-Path ".\frontend\package.json") {
    Add-Line "Build non lancé : frontend/node_modules absent. Installer les dépendances avec npm ci (si package-lock.json existe), sinon npm install."
} else {
    Add-Line "package.json absent."
}

Section "RECOMMANDATIONS DE SECURITE"
Add-Line "- Ne pas lancer de migration ni de restauration pendant ce diagnostic."
Add-Line "- Ne jamais utiliser docker compose down -v sur les données à conserver."
Add-Line "- Ne pas partager .env, clés, mots de passe, tokens ou données réelles."
Add-Line "- Tester les restaurations uniquement sur une base isolée."
Add-Line "- Le résultat de ce script ne prouve pas à lui seul la conformité fonctionnelle ou sécurité."

$Lines | Set-Content -Path $Out -Encoding UTF8
Write-Host "`nRapport généré : $Out" -ForegroundColor Green
