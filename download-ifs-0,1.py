from ecmwf.opendata import Client

# source peut aussi être "aws", "google" ou "azure" en cas de limitation sur "ecmwf"
client = Client(
    source="google",
    model="ifs",
    resol="0p1",
)

result = client.retrieve(
    stream="enfo",      # Ensemble atmosphérique IFS (ENS)
    type="pf",          # Membres perturbés (1 à 50)
    number=[1, 2],
    step=0,             # Première échéance (+0h) ; mettre 3 pour la 1re échéance prévue (+3h)
    levtype="sfc",      # Cible uniquement le fichier surface (-sfc) en 0.1°
    param=[
        "2t",           # Température à 2 m
        "2d",           # Point de rosée à 2 m
        "10u",          # Vent zonal à 10 m
        "10v",          # Vent méridien à 10 m
        "msl",          # Pression au niveau de la mer
        "sp",           # Pression de surface
    ],
    target="ifs_0p1_det_sfc_step0.grib2",
)

print(f"Run téléchargé : {result.datetime} UTC")

#deterministe
result = client.retrieve(
    stream="oper",      # Déterministe (IFS Medium-range Control Forecast)
    type="fc",          # Prévision déterministe (remplace type="pf")
    step=0,             # 1re échéance (+0h) ; mettre 3 pour +3h (précipitations, etc.)
    levtype="sfc",      # Cible le fichier -oper-fc-sfc.grib2
    param=["2t", "2d", "10u", "10v", "msl", "sp"],
    target="ifs_0p1_oper_sfc_step0.grib2",
)

print(f"Run déterministe téléchargé : {result.datetime} UTC")