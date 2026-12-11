using './annotation.bicep'

param location = readEnvironmentVariable('MOVINGOUT_ANNOTATION_LOCATION')
param appName = readEnvironmentVariable('MOVINGOUT_ANNOTATION_APP')
param image = readEnvironmentVariable('MOVINGOUT_ANNOTATION_IMAGE')
param registryServer = readEnvironmentVariable('MOVINGOUT_ANNOTATION_REGISTRY')
param pullIdentityId = readEnvironmentVariable('MOVINGOUT_ANNOTATION_PULL_IDENTITY')
param environmentId = readEnvironmentVariable('MOVINGOUT_ANNOTATION_ENVIRONMENT')
param entraClientId = readEnvironmentVariable('MOVINGOUT_ANNOTATION_ENTRA_CLIENT_ID')
param entraClientSecret = readEnvironmentVariable('MOVINGOUT_ANNOTATION_ENTRA_CLIENT_SECRET')
param editorObjectIds = split(readEnvironmentVariable('MOVINGOUT_ANNOTATION_EDITORS'), ',')
