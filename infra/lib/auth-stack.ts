// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import * as cdk from 'aws-cdk-lib';
import * as cognito from 'aws-cdk-lib/aws-cognito';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import { Construct } from 'constructs';
import * as path from 'path';
import { APP_CLIENT_SECRET_SERIAL_DEFAULT } from './app-client-secret-settings';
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
  /**
   * Which value of the app client's secret this deployment is on, the
   * setting `appClientSecretSerial` (lib/app-client-secret-settings.ts). A
   * deployment with another number than the last makes a new value. Not
   * given: 1.
   */
  appClientSecretSerial?: number;
  /** Environment name for resource name prefixing (e.g., "dev", "prod"). Undefined for backward compat. */
  environmentPrefix?: string;
}

export class AuthStack extends cdk.Stack {
  public readonly userPool: cognito.UserPool;
  public readonly userPoolClient: cognito.UserPoolClient;
  public readonly userPoolDomain: cognito.UserPoolDomain;
  /** The app client's secret, in Secrets Manager; the task's OAUTH_CLIENT_SECRET reads it. */
  public readonly appClientSecret: secretsmanager.Secret;
  /**
   * The function that sets the app client's secret (auth/app-client-secret).
   * The Compute stack calls it once its service is steady, to delete the
   * client's earlier secret.
   */
  public readonly appClientSecretFunction: lambda.Function;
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

    // The app client's secret, in Secrets Manager, with no step after
    // `cdk deploy` and no value in a template.
    //
    // - The secret resource has no value of its own. Until 2026-12 it took
    //   the client resource's `ClientSecret` attribute (Fn::GetAtt), and
    //   CloudFormation keeps a resource's resolved properties in the stack's
    //   events: the value could be read there by anyone who may read the
    //   events, for as long as the stack exists. No resource takes that
    //   attribute now (test/client-secret.test.ts and
    //   scripts/check_template_secrets.py hold it).
    // - A function of this stack (auth/app-client-secret) makes a value in
    //   its own memory, adds it to the client as a second secret, asks the
    //   pool's token address whether it knows it, and writes it to the
    //   secret. The value is in no resource property, in no answer to
    //   CloudFormation and in no log line. The function cannot read the
    //   secret and does not describe the client.
    // - Which pool, client, secret and token address the function works on
    //   is in its environment, and it refuses a request that names others:
    //   whoever may invoke it cannot have it send a value to an address of
    //   their own.
    // - The secret the client had stays until the Compute stack's service
    //   runs tasks that started with the new one; then a resource there has
    //   this function delete it (lib/compute-stack.ts). In a deployment made
    //   before this, that is the value the events hold.
    // - The secret keeps its logical id, name and ARN: the Compute stack
    //   imports the ARN, and an export in use cannot change. Only the ARN is
    //   exported.
    // - `userPoolClient.userPoolClientSecret` is not used: it is a custom
    //   resource whose answer to CloudFormation holds the secret.
    this.appClientSecret = new secretsmanager.Secret(this, 'AppClientSecret', {
      secretName: `open-webui/${envPrefix}app-client-secret`,
      description: 'Cognito app client secret of Open WebUI (set by the function of the Auth stack)',
    });
    // CDK gives a secret without a value a generated one. This one gets its
    // value from the function and from nowhere else.
    (this.appClientSecret.node.defaultChild as secretsmanager.CfnSecret)
      .addPropertyDeletionOverride('GenerateSecretString');

    const userPoolDomainName = props?.cognitoDomainPrefix ?? `open-webui-${cdk.Aws.ACCOUNT_ID}`;
    this.appClientSecretFunction = new lambda.Function(this, 'AppClientSecretFunction', {
      description: 'Sets the secret of the Open WebUI app client and deletes its earlier one',
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: 'index.handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '..', '..', 'auth', 'app-client-secret'), {
        exclude: ['__pycache__', '*.pyc'],
      }),
      // Four minutes of questions to the token address at most (it knows a
      // new secret up to about two minutes after it is added), and the
      // calls around them. The function keeps 45 seconds of this back to
      // undo and to answer, so it ends itself.
      timeout: cdk.Duration.minutes(7),
      memorySize: 256,
      environment: {
        USER_POOL_ID: this.userPool.userPoolId,
        CLIENT_ID: this.userPoolClient.userPoolClientId,
        SECRET_ARN: this.appClientSecret.secretArn,
        TOKEN_URL: `https://${userPoolDomainName}.auth.${cdk.Aws.REGION}.amazoncognito.com/oauth2/token`,
        // The check at the token address sends a callback the client has,
        // as a sign-in's own request does.
        REDIRECT_URI: callbackUrls[0],
      },
      // A group of this stack with an expiry, so that the stack needs no
      // second function to set one.
      logGroup: new logs.LogGroup(this, 'AppClientSecretFunctionLogs', {
        retention: logs.RetentionDays.ONE_MONTH,
        removalPolicy: cdk.RemovalPolicy.DESTROY,
      }),
    });
    // All the function may do: add, list and delete a secret of this pool's
    // app clients (the three actions take the pool as their resource; the
    // function is given the one client), write this secret's value and read
    // which version is current. It may not read a secret's value.
    this.appClientSecretFunction.addToRolePolicy(new iam.PolicyStatement({
      actions: [
        'cognito-idp:AddUserPoolClientSecret',
        'cognito-idp:ListUserPoolClientSecrets',
        'cognito-idp:DeleteUserPoolClientSecret',
      ],
      resources: [this.userPool.userPoolArn],
    }));
    this.appClientSecretFunction.addToRolePolicy(new iam.PolicyStatement({
      actions: ['secretsmanager:PutSecretValue', 'secretsmanager:DescribeSecret'],
      resources: [this.appClientSecret.secretArn],
    }));
    // CloudFormation calls the function directly (no provider framework,
    // whose own function would log each request). The properties name which
    // client and secret, never a value; the resource has no attribute. An
    // answer that does not come fails the resource after ten minutes, not
    // after CloudFormation's hour.
    const appClientSecretValue = new cdk.CustomResource(this, 'AppClientSecretValue', {
      resourceType: 'Custom::AppClientSecretValue',
      serviceToken: this.appClientSecretFunction.functionArn,
      serviceTimeout: cdk.Duration.minutes(10),
      properties: {
        Action: 'rotate',
        Serial: String(props?.appClientSecretSerial ?? APP_CLIENT_SECRET_SERIAL_DEFAULT),
        UserPoolId: this.userPool.userPoolId,
        ClientId: this.userPoolClient.userPoolClientId,
        SecretArn: this.appClientSecret.secretArn,
      },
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
        domainPrefix: userPoolDomainName,
      },
      managedLoginVersion: cognito.ManagedLoginVersion.NEWER_MANAGED_LOGIN,
    });
    // The function asks the pool's token address, which is there once the
    // domain is, and it runs with its role's policy in place.
    appClientSecretValue.node.addDependency(this.userPoolDomain);
    if (this.appClientSecretFunction.role) {
      appClientSecretValue.node.addDependency(this.appClientSecretFunction.role);
    }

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
