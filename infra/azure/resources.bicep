param location string = resourceGroup().location
param appName string

var suffix = uniqueString(resourceGroup().id, appName)

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: 'annotation${suffix}'
  location: location
  sku: { name: 'Basic' }
  properties: { adminUserEnabled: false }
}

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${appName}-pull'
  location: location
}

resource registryPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: registry
  name: guid(registry.id, identity.id, 'AcrPull')
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '7f951dda-4ed3-4680-a7ca-43fe172d538d')
  }
}

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: '${appName}-env'
  location: location
  properties: {
    workloadProfiles: [{ name: 'Consumption', workloadProfileType: 'Consumption' }]
  }
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: 'annotation${suffix}'
  kind: 'StorageV2'
  location: location
  sku: { name: 'Standard_LRS' }
  properties: {
    supportsHttpsTrafficOnly: true
    minimumTlsVersion: 'TLS1_2'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: true
  }
}

resource fileService 'Microsoft.Storage/storageAccounts/fileServices@2023-05-01' existing = {
  parent: storage
  name: 'default'
}

var shareNames = ['annotation-sessions', 'annotation-metrics']

resource shares 'Microsoft.Storage/storageAccounts/fileServices/shares@2023-05-01' = [for name in shareNames: {
  parent: fileService
  name: name
  properties: { enabledProtocols: 'SMB' }
}]

resource mounts 'Microsoft.App/managedEnvironments/storages@2024-03-01' = [for (name, i) in shareNames: {
  parent: environment
  name: name
  properties: {
    azureFile: {
      accountName: storage.name
      accountKey: storage.listKeys().keys[0].value
      shareName: shares[i].name
      accessMode: 'ReadWrite'
    }
  }
  dependsOn: [shares]
}]

output registryName string = registry.name
output registryServer string = registry.properties.loginServer
output pullIdentityId string = identity.id
output environmentId string = environment.id
output hostname string = '${appName}.${environment.properties.defaultDomain}'
