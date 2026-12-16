// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import * as cdk from 'aws-cdk-lib';
import * as cognito from 'aws-cdk-lib/aws-cognito';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import { Construct } from 'constructs';
import { AUTH_SETTING_DEFAULTS, AuthSettings } from './auth-settings';
import { CommandLineClient } from './command-line-client-settings';

export interface AuthStackProps extends cdk.StackProps {
  callbackUrls?: string[];
  logoutUrls?: string[];
  cognitoDomainPrefix?: string;
  /**
   * Whether people may register their own account in the pool (Managed Login
   * "Sign up" and the SignUp API). Default false: an administrator creates
   * each account (docs/AWS_DEPLOYMENT_GUIDE.md, "Review registration and
   * groups"). Set from `-c selfSignUp=on` / `deploy.sh --self-signup`.
   */
  selfSignUp?: boolean;
  /**
   * The identity providers of the application's app client, by name
   * (lib/app-client-settings.ts): `COGNITO` is the pool's own directory, any
   * other name a provider that already exists in the pool. Not given: the
   * pool's own directory alone. The setting `appClientIdentityProviders`
   * (context or deploy.config.json, bin/app.ts).
   */
  appClientIdentityProviders?: string[];
  /**
   * The least length of a password of the pool's own directory, the setting
   * `passwordMinLength` (lib/auth-settings.ts). Not given: 8.
   */
  passwordMinLength?: number;
  /**
   * Whether a second factor (an authenticator app) is each person's choice
   * or required of everyone in the pool's own directory, the setting `mfa`
   * (lib/auth-settings.ts). Not given: optional.
   */
  mfa?: AuthSettings['mfa'];
  /**
   * A second app client, for a tool that signs a person in from a terminal,
   * the setting `commandLineClientPort`
   * (lib/command-line-client-settings.ts). Not given: no such client.
   */
  commandLineClient?: CommandLineClient;
  /** Environment name for resource name prefixing (e.g., "dev", "prod"). Undefined for backward compat. */
  environmentPrefix?: string;
}

export class AuthStack extends cdk.Stack {
  public readonly userPool: cognito.UserPool;
  public readonly userPoolClient: cognito.UserPoolClient;
  public readonly userPoolDomain: cognito.UserPoolDomain;
  /** The app client's secret, in Secrets Manager; the task's OAUTH_CLIENT_SECRET reads it. */
  public readonly appClientSecret: secretsmanager.Secret;
  /** The command-line client, where the setting `commandLineClientPort` asks for one. */
  public readonly commandLineClient?: cognito.CfnUserPoolClient;

  constructor(scope: Construct, id: string, props?: AuthStackProps) {
    super(scope, id, props);

    const envPrefix = props?.environmentPrefix ? `${props.environmentPrefix}-` : '';

    // Cognito User Pool
    this.userPool = new cognito.UserPool(this, 'OpenWebUIUserPool', {
      userPoolName: `${envPrefix}open-webui-users`,
      selfSignUpEnabled: props?.selfSignUp ?? false,
      signInAliases: {
        email: true,
      },
      autoVerify: {
        email: true,
      },
      standardAttributes: {
        email: {
          required: true,
          mutable: true,
        },
        fullname: {
          required: false,
          mutable: true,
        },
      },
      passwordPolicy: {
        minLength: props?.passwordMinLength ?? AUTH_SETTING_DEFAULTS.passwordMinLength,
        requireLowercase: true,
        requireUppercase: true,
        requireDigits: true,
        requireSymbols: false,
      },
      mfa: (props?.mfa ?? AUTH_SETTING_DEFAULTS.mfa) === 'required'
        ? cognito.Mfa.REQUIRED
        : cognito.Mfa.OPTIONAL,
      mfaSecondFactor: {
        sms: false,
        otp: true,
      },
      accountRecovery: cognito.AccountRecovery.EMAIL_ONLY,
      // The pool is the user directory: it stays when the stack is deleted,
      // and refuses a delete call until its deletion protection is turned
      // off. The feature plan is written out (Essentials, what a pool
      // created without one gets) so that the template says which one it is.
      featurePlan: cognito.FeaturePlan.ESSENTIALS,
      deletionProtection: true,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });

    // User Pool Client
    const callbackUrls = props?.callbackUrls || ['https://localhost/oauth/oidc/callback'];
    this.userPoolClient = new cognito.UserPoolClient(this, 'OpenWebUIClient', {
      userPool: this.userPool,
      userPoolClientName: `${envPrefix}open-webui-app`,
      generateSecret: true,
      authFlows: {
        userSrp: true,
      },
      oAuth: {
        flows: {
          authorizationCodeGrant: true,
        },
        scopes: [
          cognito.OAuthScope.OPENID,
          cognito.OAuthScope.EMAIL,
          cognito.OAuthScope.PROFILE,
        ],
        callbackUrls,
        logoutUrls: props?.logoutUrls || ['https://localhost/auth'],
      },
      preventUserExistenceErrors: true,
      // Not given, CDK writes the pool's own directory alone: this stack
      // makes no provider. Given, the names are written as they are
      // (`COGNITO` is the pool's own directory).
      supportedIdentityProviders: props?.appClientIdentityProviders?.map(
        (name) => cognito.UserPoolClientIdentityProvider.custom(name),
      ),
    });

    // The app client's secret, written to Secrets Manager by CloudFormation
    // itself, so that no step after `cdk deploy` has to copy it.
    //
    // - The value is the client resource's own return value (Fn::GetAtt
    //   ClientSecret on the L1 resource). `userPoolClient.userPoolClientSecret`
    //   is not used: it is a custom resource (a Lambda function, an IAM
    //   statement and a DescribeUserPoolClient response that holds the secret).
    // - It lives in this stack because the attribute must not cross stacks:
    //   a cross-stack reference would publish the value as a stack export.
    //   Only the secret's ARN is exported.
    // - Its name, description and value source are fixed once created. An
    //   update of this resource makes CloudFormation read the secret's value
    //   back, which a deployment role that may not read secret values refuses,
    //   and the stack update rolls back (test/client-secret.test.ts pins them).
    const cfnClient = this.userPoolClient.node.defaultChild as cognito.CfnUserPoolClient;
    this.appClientSecret = new secretsmanager.Secret(this, 'AppClientSecret', {
      secretName: `open-webui/${envPrefix}app-client-secret`,
      description: 'Cognito app client secret of Open WebUI (set by CloudFormation)',
      secretStringValue: cdk.SecretValue.resourceAttribute(cfnClient.attrClientSecret),
    });

    // The command-line client (lib/command-line-client-settings.ts), only
    // where the setting asks for it. Every property that decides who gets a
    // token through it is written out, so that none is left to a default of
    // Cognito or of CDK (test/command-line-client.test.ts pins the list):
    //
    // - no secret, and the authorization code grant alone. The tool sends a
    //   PKCE challenge; Cognito has no property that requires one.
    // - one callback, on the loopback interface.
    // - the scope `openid` alone: no `aws.cognito.signin.user.admin`, so its
    //   access token reads and changes nothing of the person's account.
    // - the providers of the application's client, never the pool's own
    //   directory (the settings check refuses it).
    // - no sign-in through the API: the one explicit flow is the refresh of
    //   a token the client issued. No SRP, no password, no admin flow.
    // - an access token of an hour, a refresh token of a day, and a refresh
    //   token that can be revoked.
    //
    // It is the L1 resource, so that each property is the one written here
    // and none is a default of the L2 construct. With it comes an ID token,
    // also of an hour, which carries the person's attributes as the pool
    // has them.
    if (props?.commandLineClient) {
      this.commandLineClient = new cognito.CfnUserPoolClient(this, 'CommandLineClient', {
        userPoolId: this.userPool.userPoolId,
        clientName: `${envPrefix}open-webui-cli`,
        generateSecret: false,
        allowedOAuthFlowsUserPoolClient: true,
        allowedOAuthFlows: ['code'],
        allowedOAuthScopes: ['openid'],
        callbackUrLs: [props.commandLineClient.callbackUrl],
        supportedIdentityProviders: props.commandLineClient.identityProviders,
        explicitAuthFlows: ['ALLOW_REFRESH_TOKEN_AUTH'],
        accessTokenValidity: 60,
        idTokenValidity: 60,
        refreshTokenValidity: 1,
        tokenValidityUnits: { accessToken: 'minutes', idToken: 'minutes', refreshToken: 'days' },
        enableTokenRevocation: true,
        preventUserExistenceErrors: 'ENABLED',
      });
      // The pool's domain serves the newer Managed Login, which has pages
      // (an error, a provider's refusal) for a client only once the client
      // has a style. Cognito's own values: the same as the application's.
      new cognito.CfnManagedLoginBranding(this, 'CommandLineClientManagedLoginBranding', {
        userPoolId: this.userPool.userPoolId,
        clientId: this.commandLineClient.ref,
        useCognitoProvidedValues: true,
      });
      new cdk.CfnOutput(this, 'CommandLineClientId', {
        value: this.commandLineClient.ref,
        description: 'Cognito app client ID of the command-line client (no secret)',
      });
      new cdk.CfnOutput(this, 'CommandLineClientCallbackUrl', {
        value: props.commandLineClient.callbackUrl,
        description: 'The one callback URL of the command-line client',
      });
    }

    // Cognito Domain for Managed Login
    this.userPoolDomain = new cognito.UserPoolDomain(this, 'OpenWebUIDomain', {
      userPool: this.userPool,
      cognitoDomain: {
        domainPrefix: props?.cognitoDomainPrefix ?? `open-webui-${cdk.Aws.ACCOUNT_ID}`,
      },
      managedLoginVersion: cognito.ManagedLoginVersion.NEWER_MANAGED_LOGIN,
    });

    // Managed Login branding (modern responsive UI, replaces classic Hosted UI)
    new cognito.CfnManagedLoginBranding(this, 'ManagedLoginBranding', {
      userPoolId: this.userPool.userPoolId,
      clientId: this.userPoolClient.userPoolClientId,
      useCognitoProvidedValues: true,
    });

    // User Pool Groups for role mapping
    new cognito.CfnUserPoolGroup(this, 'AdminGroup', {
      userPoolId: this.userPool.userPoolId,
      groupName: 'admin',
      description: 'Admin users with full access to all features and models',
    });

    new cognito.CfnUserPoolGroup(this, 'UserGroup', {
      userPoolId: this.userPool.userPoolId,
      groupName: 'user',
      description: 'Standard users',
    });

    new cognito.CfnUserPoolGroup(this, 'PowerUsersGroup', {
      userPoolId: this.userPool.userPoolId,
      groupName: 'power-users',
      description: 'Power users with access to advanced Bedrock models',
    });

    new cognito.CfnUserPoolGroup(this, 'BasicUsersGroup', {
      userPoolId: this.userPool.userPoolId,
      groupName: 'basic-users',
      description: 'Basic users with limited Bedrock model access',
    });

    // Outputs
    new cdk.CfnOutput(this, 'UserPoolId', {
      value: this.userPool.userPoolId,
      description: 'Cognito User Pool ID',
    });

    new cdk.CfnOutput(this, 'UserPoolClientId', {
      value: this.userPoolClient.userPoolClientId,
      description: 'Cognito User Pool Client ID',
    });

    // What the app client redirects to after sign-in. A deployment's check
    // compares it with the Compute stack's address: when the two differ,
    // sign-in fails with a redirect mismatch.
    new cdk.CfnOutput(this, 'AppCallbackUrl', {
      value: callbackUrls[0],
      description: 'Callback URL registered on the app client',
    });

    new cdk.CfnOutput(this, 'CognitoDomain', {
      value: `${this.userPoolDomain.domainName}.auth.${cdk.Aws.REGION}.amazoncognito.com`,
      description: 'Cognito Hosted UI Domain',
    });
  }
}
