param location string = resourceGroup().location
param appName string
param image string
param registryServer string
param pullIdentityId string
param environmentId string
param entraClientId string
@secure()
param entraClientSecret string
@minLength(1)
param editorObjectIds array

var httpProbe = {
  httpGet: { path: '/api/pipeline/health', port: 8000 }
}

resource app 'Microsoft.App/containerApps@2024-03-01' = {
  name: appName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${pullIdentityId}': {} }
  }
  properties: {
    environmentId: environmentId
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: { external: false, allowInsecure: false, targetPort: 8000, transport: 'auto' }
      registries: [{ server: registryServer, identity: pullIdentityId }]
      secrets: [{ name: 'entra-client-secret', value: entraClientSecret }]
    }
    template: {
      containers: [{
        name: 'annotation'
        image: image
        resources: { cpu: json('1.0'), memory: '2Gi' }
        probes: [
          union(httpProbe, { type: 'Readiness' })
          union(httpProbe, { type: 'Liveness' })
        ]
        volumeMounts: [
          { volumeName: 'sessions', mountPath: '/app/saved_datasets' }
          { volumeName: 'metrics', mountPath: '/app/eval_data' }
        ]
      }]
      scale: { minReplicas: 1, maxReplicas: 1 }
      volumes: [
        {
          name: 'sessions'
          storageType: 'AzureFile'
          storageName: 'annotation-sessions'
          mountOptions: 'uid=10001,gid=10001,dir_mode=0770,file_mode=0660'
        }
        {
          name: 'metrics'
          storageType: 'AzureFile'
          storageName: 'annotation-metrics'
          mountOptions: 'uid=10001,gid=10001,dir_mode=0770,file_mode=0660'
        }
      ]
    }
  }
}

resource auth 'Microsoft.App/containerApps/authConfigs@2024-03-01' = {
  parent: app
  name: 'current'
  properties: {
    platform: { enabled: true }
    globalValidation: {
      unauthenticatedClientAction: 'RedirectToLoginPage'
      redirectToProvider: 'azureactivedirectory'
    }
    httpSettings: { requireHttps: true }
    identityProviders: {
      azureActiveDirectory: {
        enabled: true
        registration: {
          clientId: entraClientId
          clientSecretSettingName: 'entra-client-secret'
          openIdIssuer: uri(environment().authentication.loginEndpoint, '${tenant().tenantId}/v2.0')
        }
        validation: {
          defaultAuthorizationPolicy: {
            allowedPrincipals: { identities: editorObjectIds }
          }
        }
      }
    }
  }
}
