# Projet TheMeteo

## Présentation de l'application
TheMeteo est un projet développé et maintenu par AstralArchitect. C'est une application pour téléphone android qui a comme philosophie : "La météo détaillée mais compréhensible par tous."

### Pourquoi avoir développé cette application
Aujourd'hui, il existe pleins d'application de prévision météorologique. Etant un ancien utilisateur de celles-ci mais passioné de météo, j'ai fait un constat : Il existe peu, voir pas, d'application de météo qui soit simple d'utilisation, détaillée, fidèle et SANS PUB

J'ai donc décidé de programmer ma propre application.

### Quels en sont les principes
Tout d'abord, il faut avouer qu'aucun modèle ne peut fournir des prévision correctes à l'heure près à des échéances de 15 jours. Beaucoup d'applications ont fait de choix de les afficher, pas TheMeteo.

TheMeteo découpe la prévision en 3 parties :
- le court terme : de J+0 à J+1 
- le moyen terme : de J+2 à J+7
- le long  terme : de J+8 à J+15

A chaque periode, l'appli présente les prévisions d'une manière différente, d'abord en graphique simple, puis en graphique avec avec incertitude, enfin en "scénario" (Un regroupement de météo possible, 3 sont affichés par jour).

## Présentation du fonctionnement
Les prévisions officielles fournies par [Météo-France](https://meteofrance.com/), l'[ECMWF](https://www.ecmwf.int/) sont fourni dans des formats complexe (GRIB) impossibles à analyser et afficher sur téléphone. L'application utilise donc une architecture spéciale pour son fonctionnement.

### 1. Le problème
Tout d'abord, partons du problème : un serveur, ça a un prix.
Ce projet, étant un projet open-source, sans pub et donc sans rémunération, il m'est impossible de soutenir les coûts mensuels élevés d'une VM.
Alors, après maintes réflexions, j'ai trouvé une astuce qui résolvait mon problème.

### 2. Mon raisonement

Tout d'abord, le client à besoin de pouvoir récupérer les prévision que pour un seul point uniquement. De plus, il a des contraintes notamment au niveau du réseau - en effet, il peut se trouver dans une zone où la connection est mauvaise - mais aussi au niveau du processeur, les appareils mobiles ont des capacités de calcul limité mais le développeur se doit de minimiser l'utilisation de la batterie.

Nous sommes donc obligés de parser les fichiers brut pour les rendres optimisés pour la lecture d'un point.

#### Le format
J'ai donc cré mon propre format de fichier. Chaque point est encodé en séquentiel dans le fichier. Le point est une structure protobuf qui la prévision à chaque pas de temps pour ce point et d'autres métadonnées nécéssaires au fonctionement de l'application

```text
  ┌──────────────┬──────────────┬──────────────┬───────────┬──────────────┐
  │   Point 0    │   Point 1    │   Point 2    │    ...    │   Point N    │
  └──────────────┴──────────────┴──────────────┴───────────┴──────────────┘
  ◄─ Taille fixe ►
                                │
                                ▼
                ┌───────────────────────────────┐
                │ Métadonnées                   │
                ├───────────────────────────────┤
                │ Prévisions court terme        │
                ├───────────────────────────────┤
                │ Prévisions moyen terme        │
                ├───────────────────────────────┤
                │ Prévisions long terme         │
                └───────────────────────────────┘
```
<u>Shéma de la structure du fichier binaire optimisé</u>

Grâce à ce système, il est extrêmement simple d'accéder à la prévision d'un point, voici pourquoi :
- D'abord, chaque point fait exactement la même taille
- La maille des points est déjà connue à l'avance (chaque point = 0.25° par exemple)

On connait donc la position du point dans le fichier grâce à la formule :
$$\text{Index} = (y \times N_{\text{lon}}) + x \quad \text{avec} \quad y = \frac{\text{Lat}_{\max} - \text{Lat}}{\text{Taille\_Point}} \quad \text{et} \quad x = \frac{\text{Lon} - \text{Lon}_{\min}}{\text{Taille\_Point}}$$

Et on connait donc sa position en octet dans le fichier :
$$\text{Offset} = \text{Index} \times \text{Taille\_Point}$$

#### Quelques avantages et ce dont j'ai besoin
Reste donc le parsing et le service au client. Comme le parsing se fait à chaque fois que les modèles mettent à jour leurs prévisions, c'est une tâche periodique, qui ne doit traiter aucune requête entrante, dont les heures d'execution sont connues. Quoi de mieux que de la faire executer sur un home serveur.
 
!!! Note !!! : Celui-ci nécéssite une grande puissance de calcul (24Go de RAM recomandé, CPU équivalent ou superieur à un Ryzen 7 H255) et une débit réseau élévé (~500Mbps en download)

Enfin, Il nous faut un cloud où stocker les données, j'ai donc choisit ici CloudFlare R1 car il offre un quota généreux.
<img width="2635" height="666" alt="image" src="https://github.com/user-attachments/assets/636d87ea-c0a9-41b4-a890-850c1200af92" />

## Le Backend
Ce repo contient : 
1. Le code du backend de TheMeteo
2. Des script d'installation/désinstallation/MàJ
3. Le code de démons pour gérer la fréquence du CPU et la veille en fonction de cycles et de l'utilisation de l'ordi

L'installation se fait par le script ./update.sh qui installe tous les service.
